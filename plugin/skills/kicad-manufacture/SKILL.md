---
name: kicad-manufacture
description: Use when producing fabrication or assembly outputs from a KiCad board through open-kicad-mcp. That covers Gerbers, drill files, BOM, pick-and-place or CPL, IPC-2581 or ODB++, a fab-house package (JLCPCB and others), jobsets, Gerber inspection and comparison, and cost estimates. Run it only after the design passes review (kicad-review).
---

# Manufacturing outputs with open-kicad-mcp

Follow the kicad-basics rules. Outputs come from the **saved** files, so a live board must be saved first (`save_board`), and its zones refilled (`refill_zones`).

## Before any output

1. `check_pcb_readiness` must say READY. If it says NOT READY or INCOMPLETE, go back to kicad-review.
2. `validate_for_manufacturing` checks the board against the fab's capability (`fab_house`): outline, footprints, routing evidence, widths and a full DRC.
3. Settle the board origin (`set_board_origin`) if the fab or assembler expects drill and place coordinates from an auxiliary origin.

## Outputs

- **One package:** `export_manufacturing_package` writes Gerbers, drill files and, for assembly, a BOM plus a placement file that agree with each other. For JLCPCB the placement file is a CPL with pad-centroid positions and rotation corrections. This is the default choice.
- **Single outputs:**
  - `export_gerbers` and `export_drill` for the fab;
  - `export_bom` and `export_position_file` for assembly;
  - `export_ipc2581` or `export_odb` when the fab takes them;
  - `export_pcb_pdf` and `export_3d` for review and mechanical checks.
- **Repeatable runs:** `manage_jobset` stores the output set in a jobset, and `run_jobset` runs it, so every release produces the same files.

## After export

- `inspect_gerbers` lists each file's layer function, extents and drill statistics. Check that the layer count, outline and drill count are what you expect.
- `render_gerbers` shows what the fab will see. `compare_gerbers` against the previous release shows exactly what changed.
- `estimate_cost` gives a rough offline estimate for boards and assembly. It is not a quote.

Details and DFM checklist: [reference/outputs-and-dfm.md](reference/outputs-and-dfm.md).
