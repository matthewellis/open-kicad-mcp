# Handles, errors and what to do next

## Handles the server gives you

| Handle | Where it comes from | Where it goes |
|---|---|---|
| file `revision` (`r1:…`) | any read or write of a file | `expected_revision` on the next edit of that file |
| live board `revision` (`l1:…`) | live board reads and edits | `expected_revision` on the next live edit |
| `plan_revision` (`p1:…`) | a dry run | `expected_plan_revision` when applying that plan |
| toolset profile | `load_toolset`, `get_active_toolsets` | carried by the client; it only changes which tools are visible |

The server keeps no session. Every call names its files, and only these handles carry state between calls.

## Error kinds and the usual response

| Kind | Meaning | Do |
|---|---|---|
| `invalid_argument` | the request is malformed or names something impossible (a layer the board lacks, a bad reference) | fix the argument; the `field` and `reason` say which |
| `not_found` | a file, part, net or library item does not exist | check spelling; many replies carry `suggestions` |
| `ambiguous_target` | a name matches several things (a designator used twice, a footprint name in two libraries) | retry with the `uuid` or full library id from `candidates` |
| `conflict` | the file changed since you read it, or a name is taken | read again, then redo the step |
| `stale_target` | a plan's inputs changed | dry-run again and read the new plan |
| `plan_blocked` | the plan would do something unsafe (locked item, routed pad moved, unresolvable footprint) | read `reasons`, fix the cause or use the documented opt-in |
| `not_permitted` | KiCad holds the file (`file_open_in_kicad`), or the server mode forbids writes | ask the user to close the file, or work live on the board |
| `unsafe_file_fallback` | the board was seen live and KiCad no longer answers clearly | do not edit the file; reconnect KiCad or read with `board_source: "saved"` |
| `unsupported_capability` | this KiCad version or build cannot do it | tell the user; `required_version` says what would |
| `outcome_uncertain` | a live request was sent but its result is unknown | read the board again before anything else; never retry blindly |
| `readback_mismatch` | the write happened but reads back differently | report it; on a live board the user may undo in KiCad |
| `kicad_unavailable` | a live-only tool found no KiCad | ask the user to open the board, or use `launch_kicad` |

## Warnings matter

Successful replies carry `warnings`. Read them. `file_edit_not_in_editor` says a file was edited while no KiCad had it open. A KiCad that opens it later sees the change. Tool-specific warnings, such as `duplicate_reference` or `net_settings_upgraded`, say what the server did on your behalf.

## Verdicts are evidence-gated

Readiness, review and manufacturing checks report `INCOMPLETE` or a `blocked` check when something could not run. Treat that as "not checked", never as a pass. Fix the cause (missing kicad-cli, unsaved board, missing schematic) and run the check again.
