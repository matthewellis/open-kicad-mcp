# Outputs and design for manufacture

## The fab set

- Gerbers for every copper layer, both masks, both silks, both pastes (for stencils) and the outline (Edge.Cuts). `export_gerbers` defaults to the standard fabrication set.
- Drill files: plated and non-plated holes separately when the fab asks, in Excellon. Add a drill map for humans.
- Use the same origin and units for Gerbers, drill and placement files. `export_manufacturing_package` keeps them consistent for you.
- Tell the fab the stackup, finish (ENIG for fine pitch and flat pads, HASL for cost), copper weight, mask colour and any controlled impedance, in the order notes or on a fab drawing (`export_pcb_pdf` of a documentation layer).

## The assembly set

- BOM grouped by value and footprint, with manufacturer part numbers. `export_bom` builds it from the schematic; `variant` picks a KiCad 10 design variant. Fix every part flagged by `check_bom_health` first.
- Placement: `export_position_file` writes KiCad's anchor-based file. JLCPCB wants pad-centroid positions and its own rotation convention, so use `export_manufacturing_package` with `fab_house` set. Check a few rotations, polarised parts especially, against the assembler's preview.
- Do-not-populate parts must be marked so they leave both the BOM and the placement file.

## DFM checklist

- Minimum track, space, drill and annular ring above the fab's limits, with margin (`audit_manufacturing`).
- No acid traps or slivers in pours: `min_width` on zones and a fresh refill.
- Mask: no bridges between fine-pitch pads below the fab's minimum web.
- Silk off pads, at a readable size, with polarity marks for diodes, electrolytics and pin 1.
- Fiducials (at least two, ideally three, asymmetric) on assembled boards, and tooling holes if the assembler needs them.
- Through-hole parts with thermal reliefs on plane connections, so they can be soldered.
- Paste reduction on large exposed pads, and windowed paste on thermal pads.
- Courtyards clear, and no tall parts in the way of connectors or the case.
- Panelisation, if any, agreed with the fab: rails, mouse bites or V-score, fiducials on the rails.

## Release discipline

- `snapshot_project` before release, so the exact sources of a release are kept with their revisions.
- Keep each release's Gerbers. `compare_gerbers` between releases proves that only the intended changes went out.
- Re-run `check_pcb_readiness` after any late change, however small.
