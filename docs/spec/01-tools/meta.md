# Meta-tools

SPDX-License-Identifier: Apache-2.0

## Domain intro

**Purpose.** The meta-tools let a client discover what the server can do, choose which groups of tools are visible ("toolsets"), and inspect the server process itself (recent calls, counters, build and KiCad environment). They never read or write design files.

**Toolsets in this file.** None. The 8 active meta-tools below are always listed, in every operating mode, whatever is loaded. One proposed meta-tool, `reload_server`, is excluded by owner ruling (DECISIONS.md 2026-12-16; see the end of this file).

| Tool | Access | Purpose |
|---|---|---|
| `list_toolsets` | read | Catalogue of toolsets with load state |
| `load_toolset` | read (server-state) | Make one or more toolsets visible |
| `unload_toolset` | read (server-state) | Hide one or more toolsets |
| `get_active_toolsets` | read | What is loaded for this caller |
| `search_tools` | read | Ranked search over real tool names and descriptions, including unloaded tools |
| `get_recent_calls` | read | Recent call records of this process |
| `get_server_stats` | read | Aggregate call counters of this process |
| `get_server_info` | read | Version, configuration source, KiCad CLI and IPC environment, capability probe |

### Domain conventions

#### M1. Toolsets and the starter kit
- Every non-meta tool belongs to exactly one toolset. The toolset names and their files are listed in `README.md`. A build-time test must check that the declared toolset membership equals the set of registered tools.
- By default every toolset is loaded, so `tools/list` returns every tool the mode allows, in a fixed order. MCP 2026-07-28 wants one stable list, and leaves keeping definitions out of the model's context to the client. (Owner decision, 2026-12-16.)
- The **starter kit** (`project` and `config`) is the default set when `OKM_EAGER_TOOLSETS=0`.
- `OKM_EAGER_TOOLSETS=0` (or config `eager_toolsets: false`) is for clients that put every listed definition into the model's context.
- `OKM_AUTO_LOAD_TOOLSETS=1` (or config `auto_load_toolsets: true`) changes what happens when a client calls a tool whose toolset is not loaded (M5).

#### M2. Where "loaded toolsets" live (stateless protocol)
MCP 2026-07-28 has no protocol session, so the set of loaded toolsets cannot be tied to a connection. The rule is:

| Transport | Loaded set for a request |
|---|---|
| stdio, MCP 2026-07-28 | As for Streamable HTTP. |
| stdio, older revisions | If the request carries a toolset profile handle (M3), the set encoded in it. Otherwise the **process state**: one set per server process, which starts as the default set and is changed by `load_toolset` / `unload_toolset` called without a handle. |
| Streamable HTTP | If the request carries a toolset profile handle, the set encoded in it. Otherwise the **default set**: everything, or the starter kit when `OKM_EAGER_TOOLSETS=0`. HTTP requests never change process-wide visibility; `load_toolset` without a handle returns a new handle and changes nothing else. |

This keeps every HTTP request self-contained and makes one HTTP client's loads invisible to other clients.

#### M3. Toolset profile handle
- A **toolset profile handle** is an opaque string returned by `load_toolset`, `unload_toolset` and `get_active_toolsets` in the field `toolset_profile`.
- The handle is self-describing: it encodes the sorted set of loaded toolset names plus a format prefix and a short integrity checksum (for example `tp1.` followed by a base64url payload). The server keeps **no** per-handle memory, so handles survive server restarts and need no expiry. A handle grants nothing: it only selects visibility. The operating mode (M4) is always enforced on top of it.
- Clients send the handle in either of two places:
  1. as the `toolset_profile` argument of a meta-tool;
  2. in the request's `_meta` object under the key `io.github.open-kicad-mcp/toolset_profile`, on `tools/list` and `tools/call`.
  When both are present on a meta-tool call, the argument wins.
- A handle that does not decode, has a bad checksum or an unknown format prefix fails with `invalid_argument` (`field: toolset_profile`, `reason: malformed_profile`). A handle that decodes but names a toolset this build does not have is accepted. The unknown name is dropped, and the response carries a warning `unknown_toolset_in_profile`.
- Clients must treat the handle as opaque. Its encoding may change between major versions; the prefix identifies the version.

#### M4. Operating mode (`OKM_MODE`)
- Server option `OKM_MODE` (config key `mode`) with values `write` (default), `readonly`, `manufacturing`. Matching ignores case, surrounding whitespace, `-` and `_`. Any other value is a startup warning and the server **fails closed** to `readonly`.
- Every tool declares a **mode class**:
  - `read`: never changes design files, KiCad state or external processes. It may write a report or image only to an explicitly requested `output` path.
  - `export`: writes only derived output artefacts (plots, fabrication files, PDFs, snapshots). It never changes design files or live KiCad state.
  - `write`: everything else. This covers design-file writes, live KiCad mutations including selection changes, process launches and library-table edits.
- Visibility by mode: `readonly` shows `read` tools; `manufacturing` shows `read` and `export` tools; `write` shows all tools. Meta-tools are `read` and are always visible.
- A tool hidden by the mode is absent from `tools/list` and `search_tools`. A call to it fails with `not_permitted` (`tool`, `mode`, `mode_class`). This error kind is proposed for the shared table (see notes). The mode cannot be changed at runtime; changing it requires a restart.
- `readOnlyHint` annotations are independent of the mode. A tool has `readOnlyHint: true` exactly when its mode class is `read`.

#### M5. Calling a tool that is not loaded
- Tool lookup order for `tools/call`:
  1. meta-tools;
  2. tools in the request's loaded set (M2);
  3. any other registered tool;
  4. otherwise `unknown_tool` (`tool`).
- In step 3, the call fails with `toolset_not_loaded` (`tool`, `toolset`, plus a one-sentence hint to call `load_toolset`). Exception: when `OKM_AUTO_LOAD_TOOLSETS` is on, the call runs.
- Auto-load on stdio without a handle: the owning toolset is added to the process state and `notifications/tools/list_changed` is emitted after the response.
- Auto-load with a handle (either transport): the call runs, but the handle cannot be changed in place, because the client holds it. The result carries a warning `toolset_auto_loaded` naming the toolset.
- The mode check (M4) runs before the loaded check, so a mode-hidden tool always gives `not_permitted`.

#### M6. List-change notifications
- After any call that changes the stdio process state, the server sends exactly one `notifications/tools/list_changed`. It is written after the response to that call.
- Over HTTP, process visibility never changes (M2), so no notification is required. The server may still send one on any server-to-client channel the transport offers for that client.
- Every meta-tool that changes visibility also returns `list_changed: true|false` in its result, so clients without notification support know to call `tools/list` again. Some clients only pick up new tools on the next user turn, so results say so in `hint`.

#### M7. Toolset descriptors
Every toolset has `name` (snake_case), `domain` (the 01-tools file it lives in), `description` (one sentence), `tool_count` (registered tools) and `visible_count` (tools visible in the current mode). `list_toolsets` returns them in registry order. That is the order of the README table, and within a file the order in which the file lists its toolsets.

---

### `list_toolsets`
- **Toolset:** (meta) · **Access:** read · **Mode class:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Discovery entry point. Lists every toolset with its description, tool counts and whether it is loaded for this caller.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `toolset_profile` | string | no | — | Profile handle (M3). Overrides `_meta`. |
  | `include_tools` | bool | no | `false` | Also list the visible tool names of each toolset. |
- **Output:**
  - `mode` (`write|readonly|manufacturing`).
  - `profile_source` (`process|profile|default`).
  - `toolsets`: array of `{name, domain, description, tool_count, visible_count, loaded, tools?}`. `tools` is present only with `include_tools` and holds only tool names.
  - `loaded_count`, `total_tools` (sum of `tool_count`), `total_visible_tools` (sum of `visible_count`).
  - `meta_tools` (names of the always-visible tools).
  - `hint`: one sentence saying to call `load_toolset`, and that `unload_toolset` keeps context small.
- **Side effects:** none.
- **Errors:** `invalid_argument` (`toolset_profile` malformed).
- **KiCad versions:** independent of KiCad.
- **Aliases:** `list_toolboxes`, `list_tool_categories`, `get_category_tools` (the last maps to `list_toolsets` with `include_tools: true`, filtered client-side).
- **Notes:**
  - One tool works in every configuration and visibility mode. Toolset names are matched case-sensitively everywhere, but `-` is accepted as `_`.
  - Real descriptions come from `search_tools`.
- **Scenarios:** SC-META-001, SC-META-002, SC-META-010.

### `load_toolset`
- **Toolset:** (meta) · **Access:** read (changes visibility only) · **Mode class:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Make one or more toolsets' tools visible in `tools/list` and callable.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `name` | string \| string[] | yes | — | One toolset name or a non-empty array (max 64). Duplicates are removed before loading. `-` is accepted as `_`. |
  | `toolset_profile` | string | no | — | Start from this profile instead of the request's loaded set (M2). |
- **Output:**
  - `loaded`: names newly loaded, in request order.
  - `already_loaded`: names that were loaded before.
  - `unknown`: names that do not exist, with `available` (all toolset names) present only when `unknown` is non-empty.
  - `tools_added`: count of newly visible tools, after mode filtering.
  - `tools`: names of newly visible tools. Schemas and descriptions come from the next `tools/list`.
  - `toolset_profile`: handle for the resulting set. Always returned, on both transports.
  - `profile_source`: `process` when the stdio process state was changed, else `profile`.
  - `list_changed` (bool).
  - `hint`.
  - `warnings`, for example `toolset_empty_in_mode` when a loaded toolset has no tools visible in the current mode.
- **Side effects:**
  - On stdio without a handle: the process state gains the toolsets, and one `notifications/tools/list_changed` is sent if anything changed.
  - Otherwise nothing changes on the server; only the returned handle is new.
- **Errors:**
  - `invalid_argument` (`field: name`) when the input is empty, not a string or array of strings, or **every** name is unknown (reason lists them).
  - A mix of known and unknown names is a success with `unknown` populated.
  - `invalid_argument` (`field: toolset_profile`) for a malformed handle.
- **KiCad versions:** independent.
- **Aliases:** `open_toolbox`.
- **Notes:**
  - The call fails only when nothing in the request is a known toolset, whether `name` is a string or an array. This gives one rule for both shapes.
  - Loading an already-loaded toolset is a success with `list_changed: false`.
- **Scenarios:** SC-META-003, SC-META-004, SC-META-005, SC-META-011, SC-META-012.

### `unload_toolset`
- **Toolset:** (meta) · **Access:** read (changes visibility only) · **Mode class:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Hide one or more toolsets to keep the client's tool list small.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `name` | string \| string[] | yes | — | As for `load_toolset`. The value `"all"` unloads everything (the starter kit included). |
  | `toolset_profile` | string | no | — | As for `load_toolset`. |
- **Output:** `unloaded` (names removed), `not_loaded` (known but not loaded), `unknown`, `tools_removed` (count), `toolset_profile`, `profile_source`, `list_changed`, `active_toolsets` (names still loaded), `warnings`.
- **Side effects:** As for `load_toolset`, in reverse. Meta-tools are never removed.
- **Errors:** `invalid_argument` when every name is unknown or the input is malformed. Unloading a known toolset that is not loaded is a success.
- **KiCad versions:** independent.
- **Aliases:** `close_toolbox`.
- **Notes:**
  - Arrays are accepted and the output is structured.
  - There is no separate core list: the starter kit is ordinary toolsets, so unloading `project` hides its tools.
- **Scenarios:** SC-META-006.

### `get_active_toolsets`
- **Toolset:** (meta) · **Access:** read · **Mode class:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Report the loaded set that applies to this caller and return its profile handle.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `toolset_profile` | string | no | — | Decode and report this handle. |
- **Output:**
  - `active_toolsets`: array of `{name, description, tool_count, visible_count}` in load order. Load order is the order in the handle, or for process state the order of loading.
  - `total_active_tools` (visible).
  - `toolset_profile`, `profile_source` (`process|profile|default`), `mode`, `eager` (bool), `auto_load` (bool), `warnings`.
- **Side effects:** none.
- **Errors:** `invalid_argument` for a malformed handle.
- **KiCad versions:** independent.
- **Aliases:** none.
- **Scenarios:** SC-META-003, SC-META-011.

### `search_tools`
- **Toolset:** (meta) · **Access:** read · **Mode class:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Find tools by what they do. It searches every registered tool's real name and description, including tools in unloaded toolsets, and returns a ranked list that says which toolset to load.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `query` | string | yes | — | 1–200 characters. Free text; split into tokens (A-META-02). |
  | `toolset` | string | no | — | Restrict to one toolset. Unknown name → `invalid_argument`. |
  | `include_unloaded` | bool | no | `true` | Include tools whose toolset is not loaded for this caller. |
  | `limit` | int | no | `10` | 1–50. |
  | `toolset_profile` | string | no | — | Defines "loaded" for the `loaded` flag. |
- **Output:**
  - `query`.
  - `count`: number returned.
  - `total_matches`: before the limit.
  - `truncated` (bool).
  - `matches`: array, best first, of `{tool, toolset, loaded, score, mode_class, summary}`. `summary` is the first sentence of the tool's real description, cut to at most 200 characters with an ellipsis. `score` is a number in [0, 1].
  - `toolsets_to_load`: distinct toolsets of returned matches that are not loaded.
  - `hint`.
  - Meta-tools can match. Their `toolset` is `null` and `loaded` is true.
- **Side effects:** none.
- **Errors:** `invalid_argument` (empty or over-long query, bad `limit`, unknown `toolset`). No match is a success with `count: 0` and a hint pointing to `list_toolsets`.
- **KiCad versions:** independent.
- **Aliases:** none.
- **Notes:**
  - The search uses the real tool descriptions, ranks the results, never returns a tool twice, reports truncation and respects the operating mode (A-META-02).
- **Scenarios:** SC-META-007, SC-META-008.

### `get_recent_calls`
- **Toolset:** (meta) · **Access:** read · **Mode class:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Self-diagnosis. Returns the most recent tool calls handled by this server process, newest first.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `limit` | int | no | `20` | 0–100. `0` means everything buffered. |
  | `status` | string[] | no | — | Filter: any of `ok`, `error`, `not_found`, `partial`, `uncertain`. |
  | `tool` | string | no | — | Filter by exact tool name. |
- **Output:**
  - `calls`: array of records (A-META-03). Each record has:
    - `call_id` (opaque, unique per process);
    - `ts_ms` (Unix ms at start);
    - `tool`;
    - `toolset` (null for meta or unknown tools);
    - `duration_ms`;
    - `status`;
    - `error_kind`, present when `status` is `error` or `not_found`;
    - `args_bytes`, `result_bytes`;
    - `transport` (`stdio|http`).
  - `count`, `limit_applied`, `buffer_size` (100), `hint`.
  - Arguments and results are never recorded, only their sizes.
- **Side effects:** none. The call itself is recorded after it returns, so it shows up in the next call's output.
- **Errors:** `invalid_argument` (limit out of range, unknown status value).
- **KiCad versions:** independent.
- **Aliases:** none.
- **Notes:**
  - The ring buffer is per process and shared by every HTTP client of that process. Because arguments are not stored, no design data leaks between clients through this tool.
  - Whether HTTP deployments should filter records per client is an owner question.
- **Scenarios:** SC-META-013, SC-META-014.

### `get_server_stats`
- **Toolset:** (meta) · **Access:** read · **Mode class:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Aggregate call statistics for this server process.
- **Input:** none (an empty object; unknown properties → `invalid_argument`).
- **Output:**
  - `started_at_ms`, `uptime_ms`.
  - `total_calls`, `ok_calls`.
  - `error_calls`: count of `error` plus `uncertain`.
  - `not_found_calls`, `partial_calls`, `uncertain_calls`.
  - `per_tool`: map from tool name to `{total, errors, not_found, partial, uncertain, total_duration_ms, max_duration_ms, last_status, last_ts_ms}`.
  - `call_log`: `{enabled, path | null, write_errors}`, where `write_errors` counts failed appends since start.
- **Side effects:** none.
- **Errors:** none in practice.
- **KiCad versions:** independent.
- **Aliases:** `server_stats`.
- **Scenarios:** SC-META-014.

### `get_server_info`
- **Toolset:** (meta) · **Access:** read · **Mode class:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Describe the serving process and its environment. A user or model can tell which build is running, where its configuration came from, which KiCad it will use and what that KiCad can do.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `probe` | bool | no | `true` | Run the bounded KiCad probes now. When `false`, report the last cached probe and its age. |
  | `timeout_seconds` | int | no | `5` | 1–60. Upper bound for each probe. |
- **Output (sections):**
  - `server`:
    - `name` (`open-kicad-mcp`), `version`, `commit` (null if unknown);
    - `python_version`, `mcp_sdk_version`, `protocol_version`;
    - `platform` (`os`, `arch`), `executable` (interpreter path), `pid`;
    - `transports` (array of `stdio|http`), `http_address` (when HTTP is enabled).
  - `mode`: the effective `OKM_MODE`, plus `mode_source` (`environment|config_file|default|fail_closed`) and `mode_warning` when the configured value was invalid.
  - `toolsets`: `{starter_kit[], eager, auto_load, profile_header_key}`, where `profile_header_key` is the `_meta` key from M3.
  - `configuration`:
    - `source`: `explicit_path` when given by `--config`, `search_path`, or `defaults`;
    - `selected_path`, and `skipped_existing_paths` (other candidates that exist but were shadowed);
    - `environment_overrides`: names, not values, of the `OKM_*` variables that are set;
    - `allowed_roots` (the effective `OKM_ALLOWED_ROOTS`);
    - `data_dir`: the user data directory, `<user data dir>/open-kicad-mcp/`.
  - `kicad_cli`: `{path, path_source (config|environment|path|platform_default|not_found), version, probe_status (ok|not_found|timeout|failed), message}`.
  - `kicad_gui`: `{path, path_source, probe_status}`. The GUI binary is located, never started.
  - `ipc`:
    - `configured` (bool);
    - `endpoint`, redacted: the scheme and path are kept, while any credentials, query and fragment are removed. A home-directory prefix is shown as `~`;
    - `origin` (`config_file|environment|detected|unresolved`), `origin_path` (config file that set it, or null);
    - `token_set` (bool; the token value is never shown);
    - `reachable` (bool|null), `ipc_failure` (`{kind, message}`|null; kinds as in `get_kicad_status`).
  - `capabilities`: the result of the KiCad capability probe (A-META-04). It contains `kicad_version` (from IPC, else from kicad-cli), `api_version`, `probed_at_ms` and `features`. `features` is a map from capability name to `{available: bool, evidence: ipc|cli|version_table, reason?}`. It covers at least `ipc_board_edit`, `ipc_flip_items`, `ipc_selection`, `ipc_schematic_documents`, `ipc_save_copy`, `cli_pcb_import`, `cli_sch_erc_json`, `cli_pcb_drc_json` and `file_format_write_versions`.
  - `call_log`: `{enabled, path}`.
  - `warnings`: for example `kicad_cli_older_than_baseline` or `kicad_version_best_effort` (11.x).
- **Side effects:** Runs `kicad-cli version` and an IPC `Ping`/`GetVersion` when `probe` is true, each bounded by `timeout_seconds`. A failed probe is reported in a status field, never as an error. Writes nothing.
- **Errors:** `invalid_argument` only.
- **KiCad versions:**
  - 10 is the baseline.
  - On 9, `features` report the 9.x IPC surface.
  - On 11, features are probed at runtime and never inferred from the version number.
- **Aliases:** `get_installation_info`.
- **Notes:**
  - The install source and whether a newer build is on disk are not reported. Install-source proof is packaging-specific, and a newer-build check would only serve `reload_server`, which is excluded.
  - The operating mode, toolset policy and capability probe are reported.
- **Scenarios:** SC-META-015, SC-META-016, SC-META-017.

---

## Excluded (owner ruling)

### `reload_server` (excluded)
- **Proposed behaviour:** On a standalone Unix stdio server only, `reload_server` would replace the running process image with the executable now on disk, keeping the launch arguments.
- **Why it is proposed for exclusion (unsafe process self-replacement):**
  1. OKM is a Python package. An upgrade replaces modules, not a single executable, so exec-replacing the interpreter gives no atomic or verifiable "new binary" to switch to, and modules already imported would mix with new ones.
  2. The tool would be limited to one platform and one transport. On HTTP, Windows or embedded hosts it would be absent, so clients could not rely on it.
  3. Exec-replacing a process on request is a security-sensitive capability, and it needs downgrade, same-version and swap-race guards that add risk for little benefit.
  4. MCP clients already restart stdio servers, and process restarts are the normal upgrade path for HTTP deployments.
  5. Its only state benefit would be keeping the loaded-toolset state across a restart. The stateless profile handle (M3) already provides that.
- **If excluded:** Restart the server from the MCP client. `get_server_info.server.version` confirms which build is running.
- **Status:** Not built (owner ruling, DECISIONS.md 2026-12-16).
