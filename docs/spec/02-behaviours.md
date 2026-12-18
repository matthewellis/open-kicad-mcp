# 02 — Cross-cutting behaviours

SPDX-License-Identifier: Apache-2.0

These rules apply to every tool unless a tool entry in `01-tools/` says otherwise. Where a domain file has a conventions section (schematic.md §C, pcb.md §P, meta.md §M, project.md §P, config.md §C), that section refines the rules here for its domain.

---

## 1. Units and number formats

- **Lengths:** millimetres (float) in every input and output. There is no per-call unit switch.
- **Angles:** degrees, counter-clockwise as displayed on screen, normalised to [0, 360) in outputs unless an entry says otherwise.
- **Areas:** mm². **Resistance/capacitance/voltage/current** in requirement and audit data: SI base units as numbers (ohm, farad, volt, ampere); parsed component values (e.g. `100n`, `4k7`) are normalised with KiCad's value conventions (A-REV-02).
- **Images:** integer pixel sizes. PNG outputs keep aspect ratio unless an entry states otherwise.
- **Writing numbers into KiCad files:** minimal decimal form (no exponent, trailing zeros trimmed), with the precision KiCad uses for that file type (version table). Values are converted from mm to KiCad's internal nanometres and back by rounding to the nearest nanometre, so a value read and written unchanged is byte-identical.
- **IPC:** KiCad's API uses nanometres and tenths of a degree or degrees depending on message; the adapter converts. Tools never expose IPC units.

## 2. Coordinate systems

| Space | Origin | Axes | Used by |
|---|---|---|---|
| Schematic sheet | top-left of the page | +X right, **+Y down** | schematic tools |
| Board | KiCad board origin (top-left of the page frame) | +X right, **+Y down** | PCB, routing, placement, export |
| Symbol library (local) | symbol anchor | +X right, **+Y up** in the file | library tools; the pin transform into sheet space flips Y (A-SCH-04) |
| Footprint (local) | footprint anchor | +X right, +Y down | footprint authoring, placed-footprint graphics |
| Drill/place origin | auxiliary origin set by `set_board_origin` | as board | position files and plots when `use_aux_origin` is set |

- Symbol orientation: rotation 0/90/180/270 plus mirror `x` (flip about the X axis, negating screen Y) or `y` (flip about the Y axis, negating screen X), applied after rotation, matching KiCad's vocabulary.
- Footprint side: front or back; placing on the back mirrors the footprint the way KiCad's flip does (A-PCB-09). Back-side text is mirrored.
- Positions in outputs are always absolute in the space of the file the tool works on.

## 3. Grid

- **Schematic connection grid:** 1.27 mm (50 mil). Items that carry connection points snap to it: symbol and power-symbol origins, wire and bus vertices, sheet positions and sizes. Labels, junctions, no-connect markers, free text and sheet pins are written exactly as given (they are checked for connection correctness instead). Wire end points may additionally snap to a nearby pin (tolerance per tool). Responses always report the coordinates as written.
- **Symbol libraries:** pins on a 2.54 mm grid by default (`create_symbol`).
- **Boards:** no grid is imposed; values are written as given. Planners may use a configurable placement grid (placement.md).
- Off-grid detection and repair: `lint_schematic_offgrid` (schematic.md).

## 4. Identity: UUIDs, references, nets

- **UUIDs:** every new KiCad object gets a fresh random version-4 UUID. Edits keep existing UUIDs (moves, field edits, symbol replacement, footprint edits). Copies (duplicate sheet, duplicate footprint, array) get new UUIDs, and hierarchy instance paths are rewritten for copied sheets. PCB objects are addressed by KiCad's UUID ("KIID") in inputs and outputs.
- **References (designators):** a reference is unique per design (all sheet instances). New symbols default to the library prefix plus `?` (unannotated). Power symbols use `#PWR`/`#FLG` prefixes and are numbered project-wide. Footprints placed without a schematic must be given a reference; duplicates are refused (`conflict`, `reference_exists`).
- **Hierarchy instances:** each placed symbol carries one instance entry per (project, sheet-instance path) with its reference and unit. Writers compute instance paths from the project's root schematic and refuse to write if existing instance metadata is inconsistent (`stale_target`). See schematic.md §C.
- **Nets:** schematic net names follow KiCad's naming (labels, power symbols, hierarchical prefixes like `/sheet/NET`, unnamed nets as `Net-(R1-Pad1)`). Design-wide net membership is taken from a kicad-cli netlist (A-SCH-53). On KiCad 10 boards, nets are named on copper items (there is no top-level net table); on KiCad 9 boards the net table is maintained.
- **Pins** are addressed by pin number as a string (`"1"`, `"A3"`); pin names are informational.

## 5. Layers

- Layer names are KiCad canonical names (`F.Cu`, `In1.Cu`…`In30.Cu`, `B.Cu`, `F.SilkS`, `B.SilkS`, `F.Mask`, `B.Mask`, `F.Paste`, `B.Paste`, `F.Fab`, `B.Fab`, `F.CrtYd`, `B.CrtYd`, `Edge.Cuts`, `Margin`, `Dwgs.User`, `Cmts.User`, `Eco1.User`, `Eco2.User`, `F.Adhes`, `B.Adhes`, `User.1`…`User.45`). Tools also accept a board's user-assigned layer names and report both.
- Any layer that is not valid for the board (not enabled, not existing in its version, or not allowed for that item type) is refused at the tool boundary with `invalid_argument` (`field`, `reason: invalid_layer`). Unvalidated layer values must never reach KiCad over IPC (some 10.x builds crash on them).
- Numeric layer ids are a file detail handled by the version table, never exposed as inputs.

## 6. Paths and the allowed-roots rule

- Every path argument is made absolute (relative paths resolve against the `project` directory if given, else fail with `invalid_argument`), canonicalised (symlinks resolved) and checked against the allowed roots.
- **Allowed roots:** `OKM_ALLOWED_ROOTS` (path-list separator of the OS). Default when unset: the user's home directory and the system temporary directory. Paths outside fail with `path_not_allowed`. Server-owned data (the parts catalogue, call log, lock directory, temp directories) is exempt. KiCad's global library tables are writable only when KiCad's config directory is inside an allowed root.
- Output paths: tools never overwrite KiCad design files through an `output` argument (`conflict`, `reason: would_overwrite_design_file`). Export tools overwrite existing output files only with `overwrite: true` unless the entry states a different default.

## 7. Safety rules

### 7.1 Never touch the user's live KiCad from tests
- Every OKM test and harness run uses its own KiCad instance with its own config directory and IPC socket. `KICAD_API_SOCKET` must point at that socket only.
- `OKM_TEST_SANDBOX=1` (set by the test suite and harness): OKM refuses `launch_kicad` and viewer launches (`not_permitted`), refuses IPC endpoints not listed in `OKM_SANDBOX_SOCKETS`, and refuses to auto-discover the platform default socket.
- The harness refuses to start if a KiCad it did not launch is reachable at the socket it would use.

### 7.2 File safety (summary; details in 00-architecture §11)
Atomic replace; revision check before rename; cooperative per-document locks outside the project; **files KiCad has open are never written on disk** (owner ruling, DECISIONS.md "Owner rulings", 2026-12-16): while KiCad holds a file (its lock file exists, or IPC reports the document or its project open) the change goes through IPC where the IPC API covers it (the PCB on 9/10; more on 11 when the capability probe finds it), and otherwise fails with `not_permitted` (`reason: file_open_in_kicad`, `path`, hint "Close <file> in KiCad and retry"); there is no override setting; this covers schematics, libraries, library tables, `.kicad_pro`/`.kicad_dru`/`.kicad_prl`, drawing sheets, jobsets and KiCad's own settings files; refusal to edit a board KiCad may own but cannot be shown to (`unsafe_file_fallback`, pcb.md §P5); readback after write; multi-file write-ahead journal; format version never changed; unknown tokens preserved; no automatic backups.

### 7.3 Connectivity safety
Tools that create or move connectivity refuse edits that would electrically join two differently named nets or touch another net's copper (`plan_blocked` with `net_merge` / `unintended_contact`), unless the tool's purpose is to join them and the caller said so. Batches that change connectivity are all-or-nothing and name each offender.

### 7.4 Locked items
Mutations that would move, change or delete an item KiCad marks locked are refused (`plan_blocked`, `locked_item`), unless the tool takes an explicit `include_locked: true`.

### 7.5 Plan/apply
Tools whose changes are multi-object and hard to undo default to `dry_run: true`, return a `plan` and `plan_revision`, and apply only with `dry_run: false` plus a matching `expected_plan_revision` (otherwise `stale_target`). Single-object and purely cosmetic tools default to applying directly; each entry states its default.

### 7.6 Batches
Batch inputs are arrays named after their items (`items`, `wires`, `labels`, …). Each batch tool declares `atomic` (all-or-nothing) or `per_item`. Per-item failures are reported in `outcome.failed_items` with the item index.

### 7.7 Destructive operations
Tools that delete or replace user content set `destructiveHint: true`. Deletions selected by a broad filter (e.g. all tracks of a net) require `confirm: true` in addition to `dry_run: false`.

## 8. Readback and truthful results
- Results report values read back from the written file or live board, not the inputs.
- A tool that cannot prove its effect reports `outcome_uncertain` (or `readback_mismatch`), never success.
- A query that could not consult its full source (e.g. a missing sub-sheet) reports what it covered (`coverage`) and warns; it never presents a partial answer as complete.

## 9. Configuration

### 9.1 Sources and precedence
Command-line flag > environment variable > server config file > default. The server config file is TOML or JSON (by extension), selected by `--config PATH` or `OKM_CONFIG`, else the first existing of `./open-kicad-mcp.toml` and `<user config dir>/open-kicad-mcp/config.toml`. A file named explicitly is the only one used; others are reported as shadowed by `get_server_info`. A file found in the working directory may belong to somebody else's project, so it only adds to the user's own file, and only these keys: `eager_toolsets`, `auto_load_toolsets`, `compat_aliases`, `log_level`, `tool_timeout_s`, `kicad_cli_timeout_s`, `kicad_cli_concurrency`, `ipc_timeout_s`, `jlcpcb.stale_days`. Its other keys are ignored with a startup warning. A malformed selected file is a startup error (never fall through to another file). Unknown keys are a startup warning.

User and project **design preferences** (config domain) are separate: `<user data dir>/open-kicad-mcp/preferences.json` and `<project>/.okm/project.json` (config.md §C1). Project overrides user.

### 9.2 Server settings

| Env var | Config key | Default | Meaning |
|---|---|---|---|
| `OKM_CONFIG` | – | (search) | Server config file path. |
| `OKM_TRANSPORT` | `transport` | `stdio` | `stdio` \| `http` \| `both`. |
| `OKM_HTTP_ADDRESS` | `http_address` | `127.0.0.1:8765` | HTTP bind address. |
| `OKM_HTTP_ALLOWED_ORIGINS` | `http_allowed_origins` | (loopback only) | Extra allowed `Origin` values. |
| `OKM_HTTP_AUTH_ISSUER` | `http_auth.issuer` | – | Authorization server issuer; required for non-loopback binds. |
| `OKM_HTTP_RESOURCE_URI` | `http_auth.resource_uri` | – | This server's resource identifier (token audience). |
| `OKM_MODE` | `mode` | `write` | `write` \| `readonly` \| `manufacturing`; invalid → `readonly` (meta.md §M4). |
| `OKM_EAGER_TOOLSETS` | `eager_toolsets` | `1` | Load all toolsets by default; `0` starts with the starter kit. |
| `OKM_AUTO_LOAD_TOOLSETS` | `auto_load_toolsets` | `0` | Run calls to unloaded tools instead of `toolset_not_loaded`. |
| `OKM_COMPAT_ALIASES` | `compat_aliases` | `0` | Also register tool aliases as forwarding tools. |
| `OKM_ALLOWED_ROOTS` | `allowed_roots` | home + temp | Paths tools may read and write. |
| `OKM_DATA_DIR` | `data_dir` | platform data dir + `/open-kicad-mcp` | Server data (catalogue, locks, preferences). |
| `OKM_LOG_LEVEL` | `log_level` | `info` | stderr log level. |
| `OKM_CALL_LOG` | `call_log` | off | JSONL call log path. |
| `OKM_TOOL_TIMEOUT_S` | `tool_timeout_s` | 600 | Upper bound for any call. While it is not set, a tool with a timeout argument of its own, such as `run_jobset`, may run for longer. |
| `OKM_KICAD_CLI` | `kicad_cli` | (discover) | kicad-cli path; authoritative when set. |
| `OKM_KICAD_CLI_TIMEOUT_S` | `kicad_cli_timeout_s` | 300 | Default kicad-cli timeout. |
| `OKM_KICAD_CLI_CONCURRENCY` | `kicad_cli_concurrency` | 2 | Max parallel kicad-cli runs. |
| `OKM_KICAD_BINARY` | `kicad_binary` | (discover) | KiCad GUI executable for `launch_kicad`. |
| `OKM_IPC_ENDPOINT` | `ipc_endpoint` | (resolve) | KiCad IPC endpoint; else `KICAD_API_SOCKET`, else platform default. |
| `OKM_IPC_TIMEOUT_S` | `ipc_timeout_s` | 30 | IPC receive timeout. |
| `OKM_TEST_SANDBOX` | – | `0` | Sandbox mode for tests (§7.1). |
| `OKM_SANDBOX_SOCKETS` | – | – | IPC sockets allowed in sandbox mode. |
| `OKM_SCHEMATIC_VIEWER` | `schematic_viewer` | – | Command for `open_schematic_viewer`. |
| `OKM_FREEROUTING_JAR` | `freerouting.jar_path` | (discover) | Freerouting JAR. An absolute path, from the environment or the user's own or explicit config file only; a config file in the working directory cannot set it (like `jobset_commands`). A `jar_path` tool argument may name only this JAR or one the discovery search finds. |
| `OKM_JAVA` | `java` | (`JAVA_HOME`, PATH) | Java runtime for Freerouting. An absolute path, from the environment or the user's own or explicit config file only. Run as an argument vector with a reduced environment and a private home, killed with its process tree at the time limit. |
| `OKM_OFFLINE` | `offline` | `0` | Refuse every network call (`network_error`, `reason: offline_mode`). |
| `OKM_JLCPCB_DB` | `jlcpcb_db_path` | data dir | Parts catalogue SQLite file. |
| `OKM_JLCPCB_FEED_URL`, `OKM_JLCPCB_SQLITE_URL` | `jlcpcb.feed_url`, `jlcpcb.sqlite_url` | community feed | Catalogue download sources (parts-sourcing.md). |
| `OKM_JLCPCB_STALE_DAYS` | `jlcpcb.stale_days` | 14 | Age after which catalogue answers carry a staleness warning. |
| `OKM_JLCPCB_API_URL`, `OKM_JLCPCB_APP_ID`, `OKM_JLCPCB_ACCESS_KEY`, `OKM_JLCPCB_SECRET_KEY` | – (env only) | `https://open.jlcpcb.com` | JLCPCB official API (credentials never in config files or tool arguments). |
| `OKM_LCSC_API_URL` | `lcsc.api_url` | `https://wmsc.lcsc.com` | LCSC lookup endpoint for datasheet URLs. |
| `OKM_PARTS_REGISTRY_URL`, `OKM_PARTS_REGISTRY_ASSET_HOSTS` | `parts_registry.url`, `.asset_hosts` | – (no default) | Open parts registry endpoint and asset host allow-list. |
| `OKM_DIGIKEY_CLIENT_ID`, `OKM_DIGIKEY_CLIENT_SECRET` | – (env only) | – | Digi-Key credentials. |
| `OKM_DIGIKEY_API_URL` | `digikey.api_url` | `https://api.digikey.com` | Digi-Key API host (token and Product Information v4). |
| `OKM_DIGIKEY_LOCALE_SITE`, `_LANGUAGE`, `_CURRENCY` | `digikey.locale.*` | `US`, `en`, `USD` | Digi-Key locale. |
| `OKM_BACKUPS`, `OKM_BACKUP_DIR`, `OKM_BACKUP_MAX_AGE_DAYS`, `OKM_BACKUP_MAX_COUNT` | `backups`, `backup_dir`, `backup_max_age_days`, `backup_max_count` | on, `<data_dir>/backups`, 30, 20 | Timestamped copies before destructive writes, outside the project (DECISIONS.md, "File safety"). |
| `OKM_ENABLE_JLCPCB`, `OKM_ENABLE_LCSC`, `OKM_ENABLE_PARTS_REGISTRY`, `OKM_ENABLE_DIGIKEY` | `providers.<name>.enabled` | off | Opt-in network providers (owner ruling: no network calls by default). A provider tool or option that is not enabled fails with `not_permitted` (`reason: provider_disabled`, `config_key`). Credentials and URLs above are still required where listed. |
| `OKM_ENABLE_PCM`, `OKM_ENABLE_GIT_REMOTE`, `OKM_ENABLE_HTTP_LIBRARIES` | `providers.pcm.enabled`, `providers.git_remote.enabled`, `providers.http_libraries.enabled` | off | Opt-in network access for KiCad's Plugin and Content Manager, git clone/pull/push, and HTTP symbol libraries (inventory-derived tools). |
| – | `netlist_generators`, `jobset_commands` | empty | Allowlists of external generator and jobset Execute Command programs that `run_netlist_generator` and `run_jobset` may run (export-manufacturing.md E12). Never taken from tool arguments. |
| – | `netlist_generators` (array of tables) | empty | Each entry is `{name, kind: xslt\|python\|command, path, args[]}`. `name` is unique; `path` must be absolute after `~` expansion (a relative path stops the server at startup); `args` is a list of strings with the placeholders `%I`, `%O`, `%B`, `%P`. Like `jobset_commands`, read only from the user's own config file or the one named by `--config`/`OKM_CONFIG`, never from `open-kicad-mcp.toml` in the working directory. |
| – | `keep_intermediate` | `false` | `run_netlist_generator` keeps the intermediate XML beside its outputs instead of deleting it. Same source rule as `netlist_generators`. |

The service addresses above (`OKM_JLCPCB_API_URL`, `OKM_LCSC_API_URL`, `OKM_PARTS_REGISTRY_URL`, `OKM_PARTS_REGISTRY_ASSET_HOSTS`, `OKM_DIGIKEY_API_URL`) come only from the environment or the user's own config file, never from a working-directory config. They must be `https` URLs (a loopback host may use `http`, for test stubs). Credentials and other request headers beyond the defaults are sent only to the address requested: a redirect to another host, port or scheme is refused for such a request.

Credentials are accepted only from the environment, never from tool arguments or files OKM writes. A tool call whose arguments contain a credential-shaped field is refused (`invalid_argument`, `reason: credential_in_arguments`).

### 9.3 KiCad's own variables (read, never renamed)
`KICAD_API_SOCKET`, `KICAD_API_TOKEN` (IPC), `KICAD_CONFIG_HOME` (KiCad config root), `KIPRJMOD`, `KICAD10_SYMBOL_DIR`, `KICAD10_FOOTPRINT_DIR`, `KICAD10_3DMODEL_DIR`, `KICAD10_TEMPLATE_DIR`, `KICAD10_3RD_PARTY` and their `KICAD9_*` equivalents, plus user path variables from KiCad's common config. They are honoured when expanding library-table URIs and locating stock libraries.

### 9.4 Discovery (platform search orders)
- **kicad-cli:** `OKM_KICAD_CLI` → config → `PATH` → macOS `/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli` and `~/Applications/...`, Homebrew prefixes; Linux `/usr/bin`, `/usr/local/bin`, Flatpak export paths; Windows `%ProgramFiles%\KiCad\<ver>\bin\kicad-cli.exe` and `%LOCALAPPDATA%\Programs\KiCad\<ver>\bin`, newest version first.
- **KiCad GUI:** `OKM_KICAD_BINARY` → the `kicad` executable beside the resolved kicad-cli → `PATH` → platform install locations.
- **KiCad config root:** `KICAD_CONFIG_HOME` → macOS `~/Library/Preferences/kicad/<ver>`, Linux `$XDG_CONFIG_HOME/kicad/<ver>` or `~/.config/kicad/<ver>`, Windows `%APPDATA%\kicad\<ver>`; versions 10.0 then 9.0.
- **Stock library roots:** KiCad's `KICAD10_*` variables, then the install's shared data directory (macOS app bundle `SharedSupport`, Linux `/usr/share/kicad`, `/usr/local/share/kicad`, Flatpak, Windows `<install>\share\kicad`).
- **Data/config dirs:** macOS `~/Library/Application Support/open-kicad-mcp`, Linux `$XDG_DATA_HOME/open-kicad-mcp` (`~/.local/share/...`) and `$XDG_CONFIG_HOME/open-kicad-mcp`, Windows `%LOCALAPPDATA%\open-kicad-mcp` and `%APPDATA%\open-kicad-mcp`.

## 10. Evidence-gated verdicts
Every tool that issues a verdict (`run_erc`, `run_drc`, `check_pcb_readiness`, `score_placement`, audits, `run_design_review`, `validate_for_manufacturing`, planners) evaluates each check to `pass`, `fail` or `blocked` (could not run, could not be read, incomplete coverage). The combined verdict is the worst by the order **blocked > fail > pass**: any blocked check means the overall result is `INCOMPLETE` (or `blocked`), never `READY`/`pass`. A check reported by KiCad as "not run" is `null`, never zero. `needs_evidence` (placement) is a form of blocked. Shared vocabulary: gate `pass | fail | blocked`; readiness `READY | NOT_READY | INCOMPLETE` (and `NEEDS_REVIEW` for advisory review results).

## 11. KiCad version behaviours (summary)
- **10 (baseline):** new files in 10 format; boards without top-level net table; native flip over IPC from 10.0.6; live edits of footprints with a `units` block from 10.0.8; ERC JSON coordinates before 10.0.7 are scaled by 1/100 and are corrected by `run_erc` using the version stamped in the report; schematic documents may be unaddressable over IPC on some 10.x (capability-probed); writing an `active_layer` token corrupts 10 boards (never written).
- **9:** read and write in 9 format; boards keep their net table (`add_net` works only here); IPC differences handled by the capability probe; features needing 10 return `unsupported_capability` with `required_version: "10.0"`.
- **11 (best effort):** unknown tokens preserved; newer format stamps readable with a `newer_format_best_effort` warning; IPC capabilities detected at runtime.
- kicad-cli quirks: success judged by output files; non-zero exit on deprecation warnings tolerated; single-file Gerber and HPGL may be absent (capability-probed).

## 12. Network policy
Only the parts-sourcing domain (`parts_online` toolset, and catalogue downloads) and Freerouting's own behaviour touch the network. Every network tool sets `openWorldHint: true`, has a timeout, honours `OKM_OFFLINE`, and never sends project content. Freerouting is started with its usage/analytics reporting disabled.

## 13. Naming
Tool names, env vars and folders are OKM's own. Other accepted tool names appear only in "Aliases" lines.
