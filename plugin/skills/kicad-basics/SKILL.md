---
name: kicad-basics
description: Ground rules for any KiCad work through the open-kicad-mcp server. Use it before the first open-kicad-mcp tool call in a task: whenever a .kicad_pro, .kicad_sch, .kicad_pcb, .kicad_sym or .kicad_mod file is read or changed, and whenever another kicad-* skill runs. It covers loading toolsets, revisions, plan-and-apply, live versus saved boards, undo and refusals.
---

# Working with open-kicad-mcp

The server edits KiCad files as trees and never guesses. Work with it the same way: name every file, carry the handles it gives back, and read before you write.

## The rules

1. **Find the tools.** By default every tool is listed from the start: call them directly, and use `search_tools` to find one by what it does. If only the meta-tools and a starter kit are listed, `load_toolset` adds a toolset. Some clients never pick up tools added during a session; if a loaded tool still is not callable, don't retry or work around it: tell the user to run the server with every tool listed (its default).
2. **Start from facts.** Begin with `open_project`, which lists the files, their format versions and revisions, and whether KiCad has them open. Use `get_kicad_status` when you need to know whether board edits will go live or to the file.
3. **Carry revisions.** Every read returns a `revision`. Pass it back as `expected_revision` on the next edit of that file. A `conflict` means someone else changed the file, so read again before deciding anything.
4. **Plan, then apply.** Tools with `dry_run` return a plan and a `plan_revision`. Read the plan, then call again with `dry_run: false` and `expected_plan_revision` set to that value. Never apply a plan you have not read. A `stale_target` means the inputs changed, so plan again.
5. **One step per call.** Each call is one transaction: on a live board it is one KiCad undo step (`undo` in the reply), on files it is one journal entry. Keep steps small and meaningful, so each can be checked and undone on its own.
6. **Ask narrow questions.** Search (`search_symbols`, `search_footprints`) instead of listing whole libraries, and use `limit` and `offset` where a tool offers them. A reply that lists everything can be too large for your client to show you.
7. **Refusals are answers.** `not_permitted` with `file_open_in_kicad` means KiCad holds the file. Ask the user to close it, or for a board keep KiCad open so the change goes live. `plan_blocked` lists its reasons, so fix the cause. Never work around a refusal by editing files directly.

## Live or saved board

- If KiCad has the board open, board edits go **live**. The reply says `source: "live"` and `saved: false`, and nothing is on disk until `save_board` or the user saves.
- Reads take `board_source`. `auto` reads the editor's board when KiCad holds it, unsaved edits included. `saved` reads the file only.
- kicad-cli checks (`run_drc`, exports, manufacturing) read the **saved** file. After live edits, save first (`save_board`, or `run_drc` with `sync_live_board: true`), or the check sees the old board.

## Undo and checkpoints

- Before a risky series of edits, call `snapshot_project`.
- `undo_last_edit` reverts open-kicad-mcp's own file edits from the project journal. It is a dry run by default, so read what it would restore and then apply it. Live board edits are undone in KiCad (one step per call).

More detail: [reference/handles-and-errors.md](reference/handles-and-errors.md).
