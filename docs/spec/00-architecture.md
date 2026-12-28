# 00 — Architecture

SPDX-License-Identifier: Apache-2.0

open-kicad-mcp (OKM) is an MCP server, written in Python, that lets an AI assistant read, edit, check and export KiCad designs. This document describes OKM's own architecture. Tool contracts are in `01-tools/`. Cross-cutting rules (units, grid, UUIDs, configuration) are in `02-behaviours.md`, algorithms in `03-algorithms.md`, acceptance scenarios in `04-acceptance-scenarios.md`.

Binding decisions (from `DECISIONS.md`): Apache-2.0; Python with the official MCP Python SDK v2 (exact version pinned); MCP specification revision 2026-07-28 (stateless); KiCad 10 baseline, KiCad 9 supported, KiCad 11 best effort; KiCad reached only through public interfaces (S-expression files, the IPC API through kicad-python, and `kicad-cli`).

---

## 1. Design principles

1. **Never lose or corrupt user work.** Writes are atomic and revision-checked. A file that KiCad holds open is never edited behind KiCad's back. A write whose outcome is unknown is reported as unknown, never as success or failure.
2. **No hidden state.** No tool depends on an earlier call having "opened" something. Every request names its files. State the client needs to carry forward (revisions, plan revisions, toolset profiles) is returned as explicit, opaque handles.
3. **Evidence before verdicts.** A check that did not run, or whose output could not be read, makes a verdict *blocked* or *incomplete*, never *pass* (02-behaviours §10).
4. **Version handling in one place.** All knowledge of KiCad file-format versions, kicad-cli flags and IPC capabilities lives in the adapter layer (§4). Tool code asks for capabilities by name.
5. **Small default surface.** Tools are grouped in toolsets loaded on demand, so the first `tools/list` stays small.
6. **Structured results.** Every tool has an input schema and an output schema. Results are JSON (`structuredContent`), never prose to be parsed.
7. **Round-trip fidelity.** Files are edited as trees. Tokens OKM does not understand are kept in place, unchanged. The format version a file was read with is the version it is written with.

---

## 2. Python package layout

One distribution, `open-kicad-mcp`, import package `okm`. Requires Python 3.11 or newer (KiCad 10 bundles a newer interpreter, but OKM runs in its own environment and talks to KiCad over IPC and subprocesses).

```
okm/
  __main__.py            # `python -m okm` → cli.main()
  cli.py                 # command line: serve, transaction, doctor, version
  server/
    app.py               # builds the MCP server object from the registry
    transports.py        # stdio and Streamable HTTP wiring
    http_security.py     # Origin checks, bind policy, authorization hooks
    notifications.py     # list_changed emission rules
  registry/
    model.py             # ToolSpec, ToolsetSpec, mode and access classes
    toolsets.py          # toolset table (single source of truth)
    visibility.py        # mode filter + loaded-set filter + profile handles
    search.py            # search_tools index
    aliases.py           # optional compatibility aliases
  errors.py              # error kinds, OkmError, result envelope helpers
  handles.py             # revisions, plan revisions, toolset profile codec
  config/
    settings.py          # server settings (env + file), validation
    paths.py             # data/config/cache dirs, allowed roots
    preferences.py       # user/project design preferences (config domain)
  kicad/                 # ADAPTER LAYER (no MCP imports allowed here)
    sexpr/
      lexer.py parser.py tree.py writer.py   # lossless S-expression I/O
    formats/
      versions.py        # file-format version table (9, 10, 11-unknown)
      schematic.py board.py symbol_lib.py footprint.py
      project_json.py libtable.py dru.py worksheet.py
    ipc/
      endpoint.py        # endpoint resolution without connecting
      client.py          # wrapper around kicad-python
      board_identity.py  # open-document probe, seen-live latch
      commit.py          # begin/commit/drop protocol, outcome classification
    cli/
      discover.py        # kicad-cli discovery
      probe.py           # capability probe (`--help` parsing, version)
      runner.py          # subprocess runner, staging, timeouts
    capabilities.py      # merged capability view (files + cli + ipc)
    libraries.py         # library-table resolution (shared by all domains)
    locks.py             # KiCad lock-file inspection, cooperative locks
    journal.py           # multi-file write-ahead journal
    atomic.py            # atomic write helper
  domains/               # tool handlers, one package per 01-tools file
    meta/ project/ config/ schematic/ pcb/ routing/ placement/
    libraries/ verification/ export/ parts/ review/
  external/
    freerouting.py java.py http_client.py
  observability/
    calls.py             # ring buffer + optional JSONL call log
    logging.py           # stderr logging only
tests/                   # unit + integration (sandboxed KiCad only)
harness/                 # test harness (separate package `okm_harness`)
```

Rules:
- Every source file starts with `# SPDX-License-Identifier: Apache-2.0`.
- `okm.kicad` must not import from `okm.server`, `okm.registry` or `okm.domains`. Domains call the adapter; the adapter never calls domains.
- Handlers are plain async functions taking a validated input model and a `Context` (settings, adapter facade, cancellation token, logger). They return an output model or raise `OkmError`.
- Each domain package declares its tools in a `tools.py` module, which the registry imports. The registry builds the MCP tool list from those declarations.

---

## 3. Layers

```
MCP client
   │  stdio (JSON-RPC lines)  |  Streamable HTTP (/mcp)
   ▼
server/      transport, request context, notifications
   ▼
registry/    tool lookup → mode check → loaded-set check → schema validation
   ▼
domains/     tool handlers (one per tool), plan/apply logic, result shaping
   ▼
kicad/ adapter facade
   ├─ sexpr + formats    (files: .kicad_sch .kicad_pcb .kicad_sym .kicad_mod .kicad_pro .kicad_dru lib tables)
   ├─ ipc                (live KiCad through kicad-python)
   ├─ cli                (kicad-cli subprocesses)
   └─ capabilities       (one view of "what can this installation do")
   ▼
KiCad installation / files on disk / external tools (Freerouting, Java, HTTP services)
```

---

## 4. KiCad adapter layer

### 4.1 S-expression I/O (`okm.kicad.sexpr`)

- **Lexer.** Tokens: `(`, `)`, quoted strings (KiCad escaping: backslash escapes; parentheses inside strings are literal), bare atoms, numbers. Comments are not part of KiCad's format and are rejected.
- **Tree.** Each node keeps its children and the original whitespace before each child, so an unchanged subtree serialises to the same bytes. Numbers keep their original text until changed.
- **Writer.** Changed nodes are formatted KiCad-style: tab indentation for KiCad 8+ files (the existing file's indentation style wins if different), one list per line for structural nodes, short leaf lists inline, numbers with minimal decimal formatting (no exponent, trailing zeros trimmed, at most 6 decimals for mm, KiCad's precision rules from the version table). Line endings follow the input file.
- **Unknown tokens** are kept in place and unchanged. Tools never drop a child they do not understand.
- Parsing failures raise `OkmError(invalid_argument, reason="parse_failed", path, line, column)`.

### 4.2 Document models (`okm.kicad.formats`)

Thin typed views over the tree, never separate copies: reading a symbol's position reads the tree; setting it edits the tree node. One module per file type:

| Module | File | Notes |
|---|---|---|
| `schematic` | `.kicad_sch` | symbols, `lib_symbols`, wires, buses, entries, labels (local, global, hierarchical, directive), junctions, no-connects, sheets, sheet pins, text, text boxes, rectangles, images, `sheet_instances`, symbol `instances` |
| `board` | `.kicad_pcb` | general/setup, layers, stackup, nets (KiCad 9 table), footprints, pads, tracks, arcs, vias, zones, rule areas, graphics, text, dimensions, groups |
| `symbol_lib` | `.kicad_sym`, `.kicad_symdir` | symbols, units, `extends`, pins, properties |
| `footprint` | `.kicad_mod` | pads, graphics, text, models, attributes, net ties |
| `project_json` | `.kicad_pro`, `.kicad_prl` | JSON; key order and unknown keys preserved; net classes, rules, ERC settings, variants |
| `libtable` | `sym-lib-table`, `fp-lib-table` | rows, nested `Table` rows (KiCad 10), path variable expansion |
| `dru` | `.kicad_dru` | custom rules; OKM-managed blocks are delimited and replaced as a unit |

### 4.3 File-format version table (`okm.kicad.formats.versions`)

A single table maps each file type's `version` stamp to a KiCad major version and to the set of tokens and attributes that version admits (for example: which symbol attributes exist, whether a board has a top-level net table, rectangle corner radius, footprint `units` blocks). Rules:
- **Read** any version from KiCad 6 onwards; files older than 9 are read-only unless an entry says otherwise.
- **Write back in the version read.** A feature the file's version cannot hold fails with `unsupported_capability` (`capability`, `required_version`); OKM never bumps the stamp itself.
- **New files** are written with the KiCad 10 stamps. Exception: new library files placed inside a KiCad 9 project may be written in the 9 format so KiCad 9 can load them.
- **Newer, unknown version** (KiCad 11 nightly): read with unknown tokens preserved; writes are allowed only for edits that touch known node types, and the result carries a warning `newer_format_best_effort`.

### 4.4 kicad-cli runner (`okm.kicad.cli`)

- **Discovery:** `OKM_KICAD_CLI` (authoritative when set: if it does not exist, fail, no fallback) → config `kicad_cli` → `PATH` → platform install locations, newest version first (02-behaviours §9.3).
- **Capability probe:** once per process and per executable (cached by path and mtime): `kicad-cli version`, then `--help` of each subcommand OKM uses, parsed for subcommand and flag names. Tools ask the probe (`has_subcommand("sch export hpgl")`, `has_flag("pcb drc", "--refill-zones")`) instead of comparing version numbers.
- **Runs:** argument vectors only (never a shell); working directory is a private temp directory; outputs staged in that directory and published to the requested path atomically after success; only files produced by this run are reported.
- **Success rule:** the expected output files exist and are non-empty. A non-zero exit code with valid outputs is success with a warning (`cli_nonzero_exit`); missing outputs is `external_tool_failed` with `exit_code` and the last 4 KiB of stderr.
- **Timeouts:** default 300 s (`OKM_KICAD_CLI_TIMEOUT_S`), per-tool overrides in entries; on timeout the process tree is killed and `external_tool_failed` (`reason: timeout`) is returned.
- **Inputs from a live board:** when a tool needs kicad-cli to see unsaved live changes, the adapter serialises the live board over IPC to a private temp file and runs kicad-cli on that file (never on the user's file).
- **Concurrency:** at most `OKM_KICAD_CLI_CONCURRENCY` (default 2) concurrent kicad-cli processes.

### 4.5 IPC client (`okm.kicad.ipc`)

Wraps the kicad-python package (KiCad's public IPC API client). No other module talks to KiCad.

- **Endpoint resolution** (no connection made): config `ipc_endpoint` → env `KICAD_API_SOCKET` (set by KiCad for plugins it launches) → platform default socket path, adopted only if it exists, is a socket (or named pipe on Windows) and belongs to the current user. Discovery must never open the socket, because a half-completed handshake can stall KiCad's API server. When nothing was found at startup, discovery is retried on each call that needs IPC; explicitly configured endpoints are not re-probed.
- **Token:** `KICAD_API_TOKEN` when set; otherwise the token in KiCad's first reply. A learned token that KiCad refuses (`AS_TOKEN_MISMATCH`, a restarted KiCad on the same socket) is dropped, the request is sent once more without one, and cached capabilities are probed again; a token from `KICAD_API_TOKEN` is never replaced. Client name: `okm-<pid>`.
- **Liveness:** a bounded ping (2 s) before the first command of a call. Failures are classified as `ipc_failure.kind` ∈ `not_configured | no_listener | access_denied | handshake_failed | transport_error | request_failed` (02-behaviours §9.2).
- **Board identity:** every board command first matches the requested path against KiCad's open documents (pcb.md §P2). Commands are always addressed to a document; OKM never sends a command that acts on "whatever is open".
- **Seen-live latch:** process-lifetime set of boards observed open in KiCad (pcb.md §P3).
- **Commits:** every logical mutation is one begin/commit pair (one KiCad undo step) or is dropped on failure. If a mutation request was delivered but the reply was lost or undecodable, or a drop failed, the outcome is `outcome_uncertain` with `board_state: unknown` and `retry_safe: false`; OKM never retries and never falls back to editing the file in that case (pcb.md §P8).
- **Timeouts:** send 5 s, receive 30 s per command (configurable); long commands listed per tool.
- **Capability probe:** at first use per endpoint: KiCad version, plus a capability set detected by issuing harmless requests and checking for "unhandled" replies (e.g. `ipc_flip_items`, `ipc_selection`, `ipc_schematic_documents`, `ipc_board_origin`, `ipc_groups`, `ipc_save_copy`). KiCad 11 capabilities are detected this way, never assumed from the version number. Known version gates (for example native flip needs 10.0.6; live edits of footprints that carry a `units` block need 10.0.8) are recorded in the version table and combined with the probe.
- **Serialisation:** IPC requests to one KiCad endpoint are serialised (one in flight).

### 4.6 Capability view (`okm.kicad.capabilities`)

One object, built lazily and cached per call, answering: file-format features for a given file, kicad-cli subcommands and flags, IPC capabilities for the reachable KiCad, and external tools (Java, Freerouting). `get_server_info` and `get_kicad_status` report it. A missing kicad-cli is reported uniformly as `external_tool_failed` with `reason: kicad_cli_not_found` and the locations searched; a kicad-cli that lacks a needed subcommand or flag is `unsupported_capability`.

### 4.7 Library resolution (`okm.kicad.libraries`)

One resolver shared by every domain (schematic placement, footprint placement, library search, library updates): project tables, global tables in KiCad's per-version config directory (`KICAD_CONFIG_HOME` honoured), nested `Table` rows, `.kicad_symdir` symbol libraries, path variables (`KIPRJMOD`, `KICAD10_*`/`KICAD9_*` library directories, user-defined variables from KiCad's common config). Algorithms in 03-algorithms (A-LIB-02, A-LIB-03).

---

## 5. Write routing and authority

### 5.1 Schematic, library, project files
All schematic, symbol-library, footprint-library, library-table and project-file edits are file edits (KiCad 10's IPC cannot apply edits to an open schematic). **Files KiCad has open are never written on disk** (owner ruling, DECISIONS.md "Owner rulings" 2026-12-16). Before any schematic, library, library-table, project-file (`.kicad_pro`, `.kicad_dru`, `.kicad_prl`), drawing-sheet, jobset or KiCad-settings write, the server checks KiCad's lock file and, when KiCad is reachable, whether IPC reports the document (or its project) open. If KiCad holds it, the change goes through IPC where the IPC API covers it (on 9/10 only the PCB; more on 11 when the capability probe finds it); otherwise the call fails with `not_permitted` (`reason: file_open_in_kicad`, `path`, hint "Close <file> in KiCad and retry"). There is no override setting.

### 5.2 Boards
Each PCB tool declares one board access class (`live_only`, `live_preferred`, `file_only`, `project_file`, or `n/a` for reads). Reads take `board_source` (`auto` | `live` | `saved`). The full rules are in pcb.md §P (they apply to routing, placement, verification and export tools that touch boards).

### 5.3 Live snapshot
Tools needing a whole live board (scoring, planners, DRC on unsaved state, manufacturing CPL) serialise it over IPC; the snapshot is parsed like a file and never written over the user's board.

### 5.4 Guarded file fallback
The decision table for `live_preferred` writes is pcb.md §P5. In short: live when KiCad holds this exact board; file edit only when KiCad positively does not hold it (complete document list) or KiCad is unreachable, and in both cases only if this process never saw the board live and no KiCad lock file exists. A lock file present means KiCad holds the board: `not_permitted` (`file_open_in_kicad`). A lost board or an ambiguous document list (KiCad may own the board, but cannot be shown to) is refused with `unsafe_file_fallback`. A refused or uncertain live request never falls back to a file edit.

---

## 6. Explicit state handles (no sessions)

OKM keeps no per-client session. The handles below replace session state. All are opaque strings to clients; their formats are internal and versioned by prefix.

| Handle | Produced by | Consumed as | Definition |
|---|---|---|---|
| **File revision** | every read or write of a file | `expected_revision` | `r1:` + first 32 hex chars of SHA-256 of the file's bytes. |
| **Revision map** | multi-file reads/writes | `expected_revisions` | `{canonical_path: file revision}`. |
| **Live board revision** | live board reads/writes | `expected_revision` on live calls | `l1:` + SHA-256 prefix of the board as serialised by KiCad over IPC at that moment. Comparing it costs one serialisation; tools may skip it when `expected_revision` is absent and the caller did not ask for it. |
| **Plan revision** | dry runs of plan/apply tools | `expected_plan_revision` | `p1:` + SHA-256 prefix over the canonical JSON of (tool name, normalised inputs, revisions of every input file or live snapshot read, the computed plan). Any change to inputs, state or plan changes it. |
| **Project descriptor** | `open_project` | informational; its revisions feed `expected_revision` | Resolved project file set, format and generator versions, revisions, live-open status. Not a session. |
| **Toolset profile** | `load_toolset`, `unload_toolset`, `get_active_toolsets` | meta-tool argument or request `_meta["io.github.open-kicad-mcp/toolset_profile"]` | Self-describing encoding of the loaded toolset set (meta.md §M3). Grants nothing; only selects visibility. |
| **Journal id** | multi-file transactions | `okm transaction` CLI | Identifies a pending write-ahead journal (§11.3). |

The only cross-call memory the server keeps is: the stdio process's loaded-toolset set (one client per stdio process), the seen-live board latch (a safety latch that can only make the server more conservative), caches keyed by file revision (safe to drop at any time), and the observability ring buffer.

---

## 7. Error model

### 7.1 Protocol errors vs tool errors
- JSON-RPC errors are used only for protocol problems: parse error (-32700), invalid request (-32600), unknown method (-32601), invalid params at the protocol level (-32602), internal transport failure (-32603).
- Everything that happens inside a tool, including schema validation of arguments and unknown tool names, is a tool result with `isError: true` and a structured body.

### 7.2 Result envelope
- Success: `isError: false`; `structuredContent` conforms to the tool's `outputSchema`; `content` holds one text item with the same JSON (and image items for rendering tools).
- Error: `isError: true`; `structuredContent = {"error": {"kind": <kind>, "message": <one sentence>, ...kind fields, "reason"?: <code>, "hint"?: <next step>}}`; `content` mirrors it as text.
- `isError: true` means nothing was committed, except `outcome_uncertain`, which means the server cannot prove either way.
- Partial success (some items applied) is `isError: false` with `outcome.status: "partial"` and per-item failures (README, shared output conventions). An agent must never retry the already-applied items.

### 7.3 Error kinds

| kind | Fields | Meaning |
|---|---|---|
| `invalid_argument` | `field`, `reason` | Schema or semantic validation failed. Also unparseable input files (`reason: parse_failed`, `path`, `line`, `column`). |
| `not_found` | `what`, `name`, `candidates?` | File, reference, pin, net, UUID, library or library item missing. |
| `path_not_allowed` | `path` | Path outside `OKM_ALLOWED_ROOTS`. |
| `conflict` | `paths`, `reason` | Revision mismatch (`revision_mismatch`), target exists (`exists`), duplicate name/reference (`reference_exists`, `duplicate_name`). |
| `ambiguous_target` | `target`, `candidates` | Identifier matches several objects. |
| `stale_target` | `target`, `reason` | Plan revision or instance metadata no longer matches. |
| `plan_blocked` | `operation`, `reasons: [{code, message, items}]` | A safety rule refused the change. Codes include `net_merge`, `unintended_contact`, `locked_item`, `routed_pad_affected`, `api_unrepresentable_footprint`, `edge_cuts_not_single_outline`, `label_detached`, `not_a_pin`, `pin_connected`, `connected_pin_moved`, `unit_missing`, `drc_regression`. |
| `kicad_unavailable` | `ipc_failure: {kind, message}`, `reason?` | Live KiCad needed but unreachable, or no PCB editor. |
| `wrong_document` | `requested`, `open_documents`, `reason?` | KiCad holds different documents, or the list is ambiguous. |
| `unsafe_file_fallback` | `path`, `reason` | File edit refused because KiCad may own the board but cannot be shown to (`board_previously_observed_live`, `open_documents_ambiguous`). A board KiCad is shown to hold (lock file, IPC) is `not_permitted` (`file_open_in_kicad`). |
| `unsupported_capability` | `capability`, `required_version?`, `detected?` | The KiCad build, kicad-cli version, IPC API or file format version lacks the feature. |
| `external_tool_failed` | `tool`, `exit_code?`, `stderr_tail?`, `reason?` | kicad-cli, Freerouting or Java is missing (`reason: <tool>_not_found`, `searched`), or ran and failed or timed out (`reason: timeout`). |
| `outcome_uncertain` | `operation`, `board_state` (`unknown` \| `unchanged`), `retry_safe: false`, `drop_confirmed?`, `reason` | A write may or may not have landed. |
| `readback_mismatch` | `operation`, `details` | Post-write verification failed. |
| `credentials_missing` | `service`, `env_vars` | An online service needs keys or an endpoint that is not configured. |
| `network_error` | `service`, `status?`, `retry_after_s?` | Online service unreachable or rate-limited. |
| `invalid_configuration` | `path`, `reason`, `field?` | A server config or design-preference file exists but is unusable (`malformed_json`, `unreadable`, `wrong_type`). Never silently replaced by defaults. |
| `not_permitted` | `tool`, `mode`, `mode_class`; or `reason`, `path`, `hint` | Tool hidden by `OKM_MODE`; a process-launching tool under `OKM_TEST_SANDBOX`; a write to a file KiCad holds that IPC cannot carry (`file_open_in_kicad`, `file_lock_unreadable`); a network provider that is not enabled (`provider_disabled`, naming the `OKM_*` key). |
| `toolset_not_loaded` | `tool`, `toolset` | Tool exists but is not in the request's loaded set. |
| `unknown_tool` | `tool` | No such tool. |
| `internal_error` | `incident_id` | Unexpected server fault; details only in the stderr log. |

The harness checks error **kinds** (and the reason code, where a scenario names one), never message text.

---

## 8. Tool registry

### 8.1 Declarations
Each tool is declared once with: `name`; `toolset`; `mode_class` (`read` | `export` | `write`, meta.md §M4); `access` (`read`, `write-file`, `write-live`, `write-project-file`, `external`); `board_access_class` (PCB tools); MCP annotations (`readOnlyHint` is true exactly when `mode_class` is `read`; `destructiveHint`, `idempotentHint`, `openWorldHint`); `title`; `description` (first sentence is the summary used by search and toolset listings); pydantic input and output models (from which JSON Schemas are generated, closed with `additionalProperties: false` except caller-keyed maps); `aliases` (other accepted names, informational); and the handler.

### 8.2 Toolsets and meta-tools
- Toolsets are listed in one table (`registry/toolsets.py`) matching `01-tools/README.md`. The starter kit is `project` + `config`.
- The 8 meta-tools (`list_toolsets`, `load_toolset`, `unload_toolset`, `get_active_toolsets`, `search_tools`, `get_recent_calls`, `get_server_stats`, `get_server_info`) are always visible.
- Visibility for a request = meta-tools ∪ (tools whose mode class the mode allows ∩ tools in the request's loaded set). Loaded set: the toolset profile handle if present; otherwise the stdio process set, or on HTTP the default set (meta.md §M2).
- `OKM_EAGER_TOOLSETS=1` makes every toolset loaded by default. `OKM_AUTO_LOAD_TOOLSETS=1` lets a call to an unloaded tool run (meta.md §M5).
- Build-time checks (unit tests): every tool belongs to exactly one toolset; every name is snake_case and unique across tools and aliases; every input/output schema is valid JSON Schema; every tool in `01-tools` exists in the registry and vice versa.

### 8.3 Aliases
Other names accepted for OKM tools are recorded as `aliases`. They are not registered by default. With `OKM_COMPAT_ALIASES=1` the server also registers each alias as a hidden-from-search tool that forwards to the OKM tool; argument names are not translated.

### 8.4 Resources and prompts
- **Resources (read-only).** OKM exposes a small set of resource templates that mirror read tools, for clients that browse resources: `okm://project/{path}` (project descriptor), `okm://schematic/{path}/components`, `okm://schematic/{path}/nets`, `okm://board/{path}/summary`, `okm://library/symbol/{lib_id}`, `okm://library/footprint/{lib_id}`. Paths are URL-encoded absolute paths, subject to allowed roots. Each returns the same JSON as the corresponding tool.
- **Prompts.** None in v1. Workflow guidance (schematic, PCB, review, manufacturing) ships as Claude Code skills in `plugin/` (DECISIONS.md, "Guidance content").

---

## 9. Transports

### 9.1 stdio
- JSON-RPC 2.0, one message per line on stdin/stdout, UTF-8. stdout carries only protocol messages; all logs go to stderr.
- A stdio process serves exactly one client, so the process-level loaded-toolset set is that client's set. `notifications/tools/list_changed` is sent after the response to any call that changed it.
- EOF on stdin ends the process after in-flight calls finish or are cancelled (grace period 5 s).

### 9.2 Streamable HTTP (MCP 2026-07-28)
- Single endpoint path `/mcp`. `POST` carries one JSON-RPC message; responses are JSON, or an SSE stream when the request asks for progress or the call is long-running (per the transport spec). No protocol session id is issued or required; every request is self-contained.
- `GET /health` returns `ok` (no MCP semantics).
- **Bind policy:** default `127.0.0.1:8765`. Binding a non-loopback address requires authorization to be configured (below); otherwise startup fails.
- **Origin validation:** requests carrying an `Origin` header must come from `localhost`, `127.0.0.1` or `[::1]` unless `OKM_HTTP_ALLOWED_ORIGINS` lists the origin; otherwise HTTP 403. This prevents DNS-rebinding attacks.
- **Authorization:** follow the 2026-07-28 authorization rules: OKM acts as an OAuth 2.1 protected resource, publishes protected-resource metadata, validates bearer tokens (issuer, audience = this server's resource URI, expiry) and rejects token passthrough. Configured with `OKM_HTTP_AUTH_ISSUER` and `OKM_HTTP_RESOURCE_URI`. On loopback without authorization configured, requests are accepted (local single-user use). The exact metadata endpoints and headers must be re-checked against the final spec text before implementation (DECISIONS).
- **Loaded toolsets** come from the profile handle on each request (meta.md §M2–M3); HTTP requests never change process-wide visibility. Because there is no session to notify, meta-tools return `list_changed` and clients re-list.
- Older protocol revisions are supported only through the SDK's own compatibility layer.

### 9.3 Both
`OKM_TRANSPORT=both` runs stdio and HTTP in one process. The stdio client has the process set; HTTP clients use handles. The process exits when stdio ends.

---

## 10. Concurrency, cancellation, timeouts

- The server is asyncio-based. Independent tool calls may run concurrently.
- **Per-document locks** serialise writers of the same file (cooperative advisory lock files under `<user data dir>/open-kicad-mcp/locks/`, keyed by a hash of the canonical path; never inside the project). Readers take shared locks. Multi-file operations take locks in sorted path order.
- **IPC** is serialised per KiCad endpoint. **kicad-cli** concurrency is bounded (§4.4).
- **Cancellation:** MCP cancellation sets the call's token. Handlers check it between steps; subprocesses are killed; an in-flight IPC commit is allowed to finish or is dropped, and the outcome is reported (never left uncertain silently).
- **Timeouts:** per-tool defaults in entries; `OKM_TOOL_TIMEOUT_S` (default 600 s) caps any call; on timeout the same cleanup as cancellation runs and the call fails with `external_tool_failed` (`reason: timeout`) or `outcome_uncertain` if a commit was in flight.

---

## 11. File safety

### 11.1 Single-file writes
Read → plan in memory → write a uniquely named temporary sibling (`.<name>.okm-<random>.tmp`) → flush and fsync → copy the original's permissions → compare the target's current revision with the revision read (mismatch: discard, `conflict`) → rename over the target → fsync the directory → re-parse and verify (`readback_mismatch` on failure; `outcome_uncertain` if the rename's result cannot be established). New files are created with no-replace semantics.

### 11.2 Refusals
- KiCad holds the target (lock file `~<file>.lck` beside it, exact naming per version in the adapter, or IPC reports it open): every on-disk write fails with `not_permitted` (`reason: file_open_in_kicad`, `path`, hint to close it in KiCad); a lock file that cannot be inspected fails with `not_permitted` (`reason: file_lock_unreadable`). PCB changes that IPC covers go live instead (pcb.md §P5). No override exists (owner ruling, DECISIONS.md "Owner rulings" 2026-12-16). The lock file is never removed or judged stale by OKM.
- Board files follow pcb.md §P.

### 11.3 Multi-file transactions
Operations that must change several files together (create project, rename project, add/duplicate/delete hierarchical sheets, renumber pages, back-annotation, Eagle import) use a write-ahead journal in `<project>/.okm/journal/<id>.json` (private permissions): for every target, the expected before-revision (or "must not exist") and the full replacement bytes. Protocol: write and fsync the journal → verify every before-image → replace targets one by one atomically → verify after-images → delete the journal. On failure before any replacement: delete the journal. On failure mid-way: roll back targets that still equal their replacement; leave the journal for recovery. CLI: `okm transaction status <project-dir>` (per target: `pending | applied | divergent`), `okm transaction recover <project-dir>` (roll forward only targets equal to their before- or after-image; divergent targets block), `okm transaction abandon <project-dir> <id> --force` (renames the journal to `<id>.abandoned.json`, touches no target). The server reports pending journals for a project in `open_project`.

### 11.4 Format preservation
Never change a file's format version stamp (§4.3). Never drop unknown tokens. Never reformat untouched parts of a file.

### 11.5 Backups
Before any destructive write, a timestamped copy goes to the per-user backup folder, outside the project (DECISIONS.md, "File safety"). Backups are on by default and pruned by age and count (`OKM_BACKUPS`, `OKM_BACKUP_DIR`, `OKM_BACKUP_MAX_AGE_DAYS`, `OKM_BACKUP_MAX_COUNT`; 02-behaviours §8).

### 11.6 Project state folder
OKM's per-project state lives in `<project>/.okm/` (`project.json` preferences, `requirements.json`, `part_evidence.json`, `cpl-corrections.json`, `baselines/`, `snapshots/`, `journal/`). `rename_project` and `snapshot_project` carry it along. `create_project` writes a `.okm/.gitignore` that ignores `journal/` and `snapshots/`.

---

## 12. Observability
- Every `tools/call` is recorded in an in-memory ring buffer (last 200) with: call id, tool, toolset, start time, duration, status (`ok | error | partial | uncertain | not_found`), error kind, argument size in bytes (not values). Exposed by `get_recent_calls` and `get_server_stats`.
- Optional append-only JSONL log at `OKM_CALL_LOG` (path) — off by default. Logging failures never fail a call.
- Diagnostics go to stderr; level from `OKM_LOG_LEVEL` (`error | warning | info | debug`, default `info`).
- No telemetry is sent anywhere.

---

## 13. Command line

```
okm serve [--transport stdio|http|both] [--http-address HOST:PORT] [--config PATH]   # default: serve stdio
okm doctor [--json]                      # print discovery + capability probe, then exit
okm transaction status|recover|abandon ...   # §11.3
okm version
```
`python -m okm` is equivalent to `okm`. Configuration precedence: command-line flag > environment variable > config file > default (02-behaviours §9).

---

## 14. Test harness (architecture)

Separate package `okm_harness` in the same repository; it never imports `okm` internals.

- **Server under test:** OKM runs as an MCP stdio server in an isolated sandbox. The harness drives it step by step, using OKM tool names and arguments.
- **Scenarios** come from `04-acceptance-scenarios.md` (machine-readable form generated from it: one YAML per scenario with fixture, steps and expectations).
- **Oracles:** kicad-cli and a private sandboxed KiCad. For example, kicad-cli must accept every file OKM wrote, and its ERC, DRC, netlist and BOM output must match what the scenario expects.
- **Checks, per step:** (1) resulting KiCad files, parsed and normalised (UUIDs, timestamps, ordering, float formatting ignored; positions within 0.001 mm); (2) kicad-cli oracles (ERC/DRC by violation type counts, netlist as sets of (reference, pin) per net, BOM rows); (3) declared key fields of the reply; (4) error kind.
- **Tool status list:** `harness-mapping.tsv` lists every OKM tool and its harness status.
- **Isolation:** each case runs in a throwaway copy of its fixture. Live cases use a harness-launched KiCad with its own config directory and IPC socket path; `KICAD_API_SOCKET` points only at that socket. The harness refuses to start if a KiCad it did not launch is reachable at the configured socket. OKM's own tests follow the same rule (`OKM_TEST_SANDBOX=1` additionally makes OKM refuse `launch_kicad` and viewer launches).
- **Outputs:** JSON and Markdown reports, with `pass`, `fail` or `missing` (tool not built yet) for each step, and a per-tool summary.
- **Fixtures** are generated by harness code or drawn by hand under Apache-2.0.

---

## 15. Dependencies and licences

| Purpose | Candidate | Licence | Note |
|---|---|---|---|
| MCP | MCP Python SDK v2 | MIT | pin exact version |
| Schemas | pydantic v2 | MIT | |
| IPC | kicad-python | verify (published by KiCad) | must be Apache-compatible; owner to confirm |
| HTTP server | the SDK's ASGI app + uvicorn | BSD | |
| HTTP client | httpx | BSD | online parts services |
| Process listing | psutil | BSD | `get_kicad_status` |
| Polygon booleans | pyclipper | MIT | SVG logo import, zone geometry |
| Raster/PNG diff | Pillow | HPND (MIT-style) | visual baselines |
| SVG rasterising | `resvg-py` (bundled resvg 0.48.1) | Apache-2.0 OR MIT | `render_schematic`, `render_board` PNG; CairoSVG (LGPL) and PyMuPDF (AGPL) excluded pending owner policy on LGPL |
| SQLite | stdlib `sqlite3` | PSF | parts catalogue |

No GPL/AGPL runtime dependency is bundled. KiCad, kicad-cli, Java and Freerouting are external programs invoked as subprocesses and never vendored.
