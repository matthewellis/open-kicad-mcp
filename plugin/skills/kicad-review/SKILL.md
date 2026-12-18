---
name: kicad-review
description: Use when checking a KiCad design through open-kicad-mcp. That covers ERC, DRC, schematic-to-board parity, decoupling and power audits, the BOM check, fab readiness, managing exclusions and violation severities, and any "is this ready?", "what's wrong?" or "review my design" question. Not for making the design changes themselves (kicad-schematic, kicad-pcb).
---

# Design review with open-kicad-mcp

Follow the kicad-basics rules. Review is a loop: **check, fix, re-check**. A finding is closed only when a fresh check no longer reports it, or it carries a reasoned exclusion.

## The loop

1. **Make the inputs current.** On a live board, save first: `save_board`, or `run_drc` with `sync_live_board: true`. kicad-cli checks read files, and fills must be fresh, so pass `refill_zones: true` to `run_drc`.
2. **Schematic.** `run_erc`. Fix errors before warnings. An error you cannot fix by design needs a written reason before it is excluded.
3. **Board.** `run_drc` (summary), then `get_drc_violations` to page and filter by rule. Schematic parity is part of DRC: a parity issue means the board and schematic disagree, so sync (`update_pcb_from_schematic`) rather than exclude.
4. **Design audits.** `run_design_review` runs ERC, the schematic audits (`audit_decoupling`, `audit_power_rails`, `audit_connections`, `check_bom_health`), the DFM audit and DRC in one call, with capped findings and exact counts. `check_design_requirements` compares the design with the recorded requirements.
5. **Gate.** `check_pcb_readiness` answers READY, NOT READY or INCOMPLETE, with evidence per check. INCOMPLETE means something did not run, so find out why. Never read it as a pass.
6. **Repeat** after each fix batch until READY.

## What not to do

- Don't lower a severity or add an exclusion to make a number go down. `set_check_settings` and `manage_exclusions` are for deliberate, documented decisions. Pass a `comment` saying why.
- Don't trust a stale report. `get_drc_violations` refuses a report that no longer matches the board unless asked, so keep it that way.
- Don't fix a DRC clearance error by shrinking the rule. Move copper, or change the class only when the electrical need allows it.

How to read the results, and which fixes are usual: [reference/checks.md](reference/checks.md).
