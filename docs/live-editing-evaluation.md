# Editing with documents open in KiCad: an evaluation of the IPC route

Written 2026-12-18. The question: can the server edit a design while the user keeps it open in KiCad, by going through KiCad's IPC API instead of the files? This note gives the facts, measured on KiCad 10.0.6, and the options. The options that change the rule "never write a file KiCad has open" (DECISIONS.md, "File safety") need an owner ruling before anyone builds them.

## What happens today

While KiCad holds a file (it has a lock file `~<name>.lck`, or IPC reports the file open), the server never writes that file on disk. Where IPC can make the change, the server makes it live; otherwise it refuses with `not_permitted` (`file_open_in_kicad`).

| Situation (KiCad 10) | Tools that work | Tools refused |
|---|---|---|
| Board open in the PCB editor, API on | 86 `live_preferred` and 5 `live_only` PCB tools edit the live board | 10 `file_only` board tools (layers, stackup, board setup, `add_net`, Gerber import, file upgrade, undo), and the 18 `project_file` tools (net classes, design rules, project settings). The PCB editor also locks the `.kicad_pro`. |
| Schematic open in the schematic editor | All schematic reads, from the saved file | About 80 schematic write tools (`sch_edit` 31, `sch_wiring` 21, `sch_hierarchy` 16, `sch_layout` 6, plus design blocks, drawing sheets, templates, simulation) |
| Board open, schematic closed | Schematic edits that write only sheet files | Schematic edits that also write the `.kicad_pro` |

Counts come from the spec's board access classes and the server's tool registry.

Reads have a second problem. A tool that reads a schematic the user is editing sees the last saved file, not the unsaved changes in the window.

## What KiCad 10.0.6 answers over IPC (measured)

Two probes ran against private, sandboxed KiCad 10.0.6 instances (own config folder, own socket, throwaway copy of the divider fixture), never against the user's KiCad.

**Schematic editor (eeschema), with a schematic open:**

| Command | Result |
|---|---|
| Lock file `~divider.kicad_sch.lck` | Created once loading finishes |
| `GetOpenDocuments` (schematic) | Answers: lists the open schematic |
| `GetVersion` | "no handler available" |
| `GetItems` (read symbols) | "no handler available" |
| `RevertDocument` (reload from disk) | "no handler available" |

So on KiCad 10 the schematic editor can say what it has open, but cannot read, change, save or reload a schematic over IPC. kicad-python 0.9.3 does ship a schematic API, but every part of it is marked "KiCad 11", and its `kipy.schematic` module does not import (it needs a `PageSettings` type the package lacks). `is_document_modified`, which tells whether the user has unsaved changes, is also KiCad 11 only.

**PCB editor (pcbnew), with a board open:**

| Command | Result |
|---|---|
| Lock files | `~divider.kicad_pcb.lck` and `~divider.kicad_pro.lck` |
| `GetNetClasses` / `SetNetClasses` | Both work |
| `SaveDocument` | Works |
| `RevertDocument` | Works; the board stays open |
| `set_enabled_layers` (from kicad-python 0.5, KiCad 9.0.5) | In the API; not probed |

Of these, the server uses only save. It never calls `SetNetClasses`, `RevertDocument` or `set_enabled_layers`.

The probes started the editors on their own, not from KiCad's project manager, which runs both editors in one process. The project manager may answer differently; that is worth one more probe before building anything.

## Options

### 1. Use more of the PCB editor's API (no rule change)

- **Net classes live.** When KiCad holds the project, send class definitions (name, priority, board and schematic settings) through `SetNetClasses` instead of refusing. The `NetClass` message has no field for net-to-class pattern assignments, so `assign_net_to_class` may still need the file.
- **Layer count live.** `set_enabled_layers` may cover `add_layer` and `set_board_layers` when the stackup does not change. There is no IPC setter for the stackup on KiCad 10, so `set_stackup_layer` and stackup-changing calls stay file-only.

These follow the current rule (live where IPC covers the change) and reduce refusals for the most common setup: the PCB editor left open while the assistant works.

### 2. Save, edit the file, revert (PCB only; needs an owner ruling)

For the 10 `file_only` board tools and the rest of the project-file tools: save the board through IPC, write the file, then `RevertDocument` so KiCad reloads it.

- **For:** every command it needs works on 10.0.6. The board stays open, and the user sees the result.
- **Against:**
  - It writes a file KiCad holds, which the current rule forbids.
  - The save writes the user's unsaved work to disk without asking.
  - The revert clears KiCad's undo history.
  - An edit the user makes between the save and the revert is lost.
  - KiCad 10 cannot report unsaved changes, so the server cannot check first.
- **Mitigations:** make it opt-in per call (`reload_in_kicad: true`). Refuse when the server cannot show the board is unchanged: read it over IPC before saving, and compare after. Use the server's own journal and backup so `undo_last_edit` still works.

### 3. Schematic on KiCad 10

There is no IPC route. The choices:

- **Keep refusing** (today). Improve the message: name the schematic editor as the thing to close, and say the PCB editor can stay open.
- **Write anyway and ask the user to reload** (File → Revert in KiCad). The server cannot reload the schematic, and cannot tell if the user has unsaved changes, so either the user's edits or the server's are lost if the user saves. Not recommended.
- **Warn on stale reads.** When the schematic editor has the file open, add a warning to schematic reads that unsaved changes in KiCad are not included.

### 4. Schematic on KiCad 11

KiCad 11's API adds schematic reading and editing, document open and close, save and revert, and `is_document_modified`. With that, schematic tools can follow the PCB pattern: live when KiCad holds the file, file otherwise. Option 2 also becomes safe, because the server can check for unsaved changes first. This needs kicad-python 0.10 or later and testing against KiCad 11 nightlies, behind the capability probe (the KiCad 11 watchlist in `docs/spec/05-open-questions.md`).

## Recommendation

1. Do option 1 now. It is within the current rules and removes refusals in the PCB-editor-open case.
2. Do option 3's message and stale-read warning now. They are small changes.
3. Start option 4 against KiCad 11 nightlies. It is the only route to editing an open schematic.
4. Decide on option 2 only if the PCB file-only refusals still hurt after option 1. If it goes ahead, make it opt-in.
5. Before building any of these, probe KiCad's project manager (both editors in one process) and the latest 10.0.x release (10.0.8), whose API version kicad-python 0.9.3 reports.
