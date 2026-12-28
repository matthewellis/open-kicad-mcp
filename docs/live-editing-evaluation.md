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
| `GetNetClasses` / `SetNetClasses` | Both answer, but see below: a save after `SetNetClasses` hangs KiCad |
| `SaveDocument` | Works |
| `RevertDocument` | Works; the board stays open |
| `set_enabled_layers` (from kicad-python 0.5, KiCad 9.0.5) | Works: adds `In1.Cu`/`In2.Cu` (type signal) and `User.1`; the file is unchanged and a later save works. Adds no stackup rows |

Follow-up probes (2026-12-19) on net classes:

- Units: board settings are in nm; vias are a via stack (drill diameter, size of the first copper layer); colours are RGBA floats. Schematic sizes come back in units of 100 nm (a 10 mil wire reads 2540). `line_style` is never reported, even after it is set.
- Merge mode: an existing class changes only when it is sent with its type cleared or explicit; sent back as received (implicit) the change is ignored. Replace mode, sending every class as received, zeroed a class's track width.
- **Save hangs:** after any `SetNetClasses` call, even one that only creates a new class, the next save or save-as timed out in 4 runs out of 4, and KiCad stopped answering (its main thread was in exit, waiting for the API server's thread). After an origin move or `set_enabled_layers`, save and save-as work at once.

The server uses save and save-as, and now `set_enabled_layers` (option 1). It never calls `SetNetClasses` or `RevertDocument`.

The probes started the editors on their own, not from KiCad's project manager, which runs both editors in one process. The project manager may answer differently; that is worth one more probe before building anything.

## Options

### 1. Use more of the PCB editor's API (no rule change)

- **Net classes live: not done.** `SetNetClasses` would let the class tools work with the project open, but on 10.0.6 it makes the next save hang KiCad (above), which risks the user's work. The class tools keep refusing while the project is open. Re-probe on 10.0.8 and on KiCad 11; ship only on a release where a save after `SetNetClasses` works, and gate on that release. The `NetClass` message has no field for net-to-class pattern assignments, so `assign_net_to_class` would still need the file.
- **Layer count live: done (2026-12-19).** `add_layer` and `set_board_layers` add layers through `set_enabled_layers` while the board is open. KiCad's API adds layers only with KiCad's names and the signal type, writes no stackup rows and cannot undo the change, so a live call is refused when it removes layers, names or types them, gives user layers a side, or adds copper to a board with a stackup section. There is no IPC setter for the stackup on KiCad 10, so `set_stackup_layer` stays file-only.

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

The work that follows from this evaluation, for every tool, is planned in [ipc-plan.md](ipc-plan.md).

1. Option 1: layers are done; net classes wait for a KiCad release whose save survives `SetNetClasses`.
2. Do option 3's message and stale-read warning now. They are small changes.
3. Start option 4 against KiCad 11 nightlies. It is the only route to editing an open schematic.
4. Decide on option 2 only if the PCB file-only refusals still hurt after option 1. If it goes ahead, make it opt-in.
5. Before building any of these, probe KiCad's project manager (both editors in one process) and the latest 10.0.x release (10.0.8), whose API version kicad-python 0.9.3 reports.
