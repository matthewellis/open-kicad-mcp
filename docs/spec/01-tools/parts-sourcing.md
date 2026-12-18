# Parts sourcing: JLCPCB catalogue, datasheets, part qualification, registry, Digi-Key

SPDX-License-Identifier: Apache-2.0

## Domain intro

This domain helps choose orderable parts and record that choice in the design. Most of it works offline against a local SQLite copy of the JLCPCB/LCSC parts catalogue that OKM builds from a public community feed. A second toolset reaches network services (an open parts registry and Digi-Key) that need configuration or keys.

| Toolset | Tools | Count |
|---|---|---|
| `parts` (local catalogue, datasheets, selection) | `download_jlcpcb_database`, `get_jlcpcb_database_stats`, `search_jlcpcb_parts`, `get_jlcpcb_part`, `suggest_jlcpcb_alternatives`, `qualify_part`, `get_datasheet_url`, `enrich_datasheets`, `set_part_selection` | 9 |
| `parts_online` (network services) | `search_parts_registry`, `get_registry_part`, `download_registry_part`, `digikey_test_connection`, `digikey_search_parts`, `digikey_check_library_availability` | 6 |

Total: 15 active tools.

**Owner ruling (DECISIONS.md "Owner rulings", 2026-12-16): no network calls by default.** Every online provider is an opt-in plug-in, off by default, enabled only by explicit `OKM_*` configuration (and credentials where needed):

| Provider | Enable key | Tools / options it gates |
|---|---|---|
| JLCPCB/LCSC catalogue download (community feed or official API) | `OKM_ENABLE_JLCPCB=1` | `download_jlcpcb_database` |
| LCSC lookups (datasheet URL API) | `OKM_ENABLE_LCSC=1` | `get_datasheet_url` and `enrich_datasheets` with source `lcsc_api` |
| Open parts registry | `OKM_ENABLE_PARTS_REGISTRY=1` (plus `OKM_PARTS_REGISTRY_URL`) | `search_parts_registry`, `get_registry_part`, `download_registry_part` |
| Digi-Key | `OKM_ENABLE_DIGIKEY=1` (plus credentials) | `digikey_test_connection`, `digikey_search_parts`, `digikey_check_library_availability` |

A gated tool or option called while its provider is off fails with `not_permitted` (`reason: provider_disabled`, `config_key`), makes no network request, and is listed by `search_tools` with that note. Offline features (querying an existing local catalogue, `qualify_part`, `suggest_jlcpcb_alternatives`, `set_part_selection`, datasheet sources `catalogue` and `lcsc_pattern`) need no provider. The provider framework and offline features ship in M8; full build-out of every provider is roadmap phase M14 (deferred work, not an exclusion).

### Domain conventions

- **Catalogue file.** One SQLite file, path from env `OKM_JLCPCB_DB` (absolute) or the server config key `jlcpcb_db_path`, else `<user data dir>/open-kicad-mcp/jlcpcb/catalogue.sqlite`. The catalogue path and its directory are always readable and writable by these tools regardless of `OKM_ALLOWED_ROOTS` (they are server data, not user design files). There is no per-call path argument.
- **Our schema only.** The catalogue uses OKM's own layout (A-PRT-01), identified by SQLite `application_id` and a `meta` row. Any other database at the catalogue path (the raw community feed, another tool's database) is refused by every reading tool with `invalid_argument` (`reason: foreign_catalogue_schema`, naming the first missing table/column or the wrong id). A missing catalogue is `not_found` (`what: jlcpcb_catalogue`) with a hint to run `download_jlcpcb_database`, except in `get_jlcpcb_database_stats`, which reports `exists: false`.
- **LCSC ids.** Inputs accept `C123456`, `c123456` or `123456` (whitespace trimmed); exactly one optional leading `C`/`c` is stripped and the rest must be 1–10 digits; outputs are always `C<digits>` (A-PRT-04).
- **Prices.** Unit prices are USD as published in the snapshot. `price_tiers` is `[{min_qty, unit_price}]` sorted by `min_qty`. `unit_price` (single number) is the first tier. Prices and stock are a snapshot: every part record carries `snapshot_observed_at`.
- **Library tier.** `basic` | `preferred` | `extended` (JLCPCB assembly classes). Outputs describe Basic parts as "no per-part assembly setup fee" and Extended as "may carry a per-part setup fee" without quoting amounts.
- **Part record** (shared output shape, "PartRecord"): `{lcsc, mpn, manufacturer, package, category, subcategory, library_tier, description, datasheet_url|null, stock, unit_price|null, price_tiers[], solder_joints|null, snapshot_observed_at}`.
- **Network.** Tools that can make network requests have `openWorldHint: true`. All HTTP uses timeouts (connect 15 s, read 60 s unless stated), a non-identifying generic User-Agent, HTTPS only (except loopback hosts for tests), and the retry policy of A-PRT-02. Server-wide env `OKM_OFFLINE=1` makes every network step fail fast with `network_error` (`reason: offline_mode`).
- **Credentials** come only from environment variables (`OKM_DIGIKEY_CLIENT_ID`, `OKM_DIGIKEY_CLIENT_SECRET`, `OKM_JLCPCB_APP_ID`, `OKM_JLCPCB_ACCESS_KEY`, `OKM_JLCPCB_SECRET_KEY`). No tool has a credential parameter. A call carrying an unknown argument whose name looks like a credential (contains, case- and separator-insensitively, `secret`, `token`, `password`, `apikey`, `clientid`, `accesskey`) is rejected with `invalid_argument` (`field: <name>`, `reason: credential_in_arguments`), the value is never echoed or logged, and the message advises rotating it. Every error message is scrubbed of credential values and tokens (replaced with `***`).
- **Schematic writes** (`enrich_datasheets`, `set_part_selection`) follow the schematic safe-write rules of 02-behaviours: guarded atomic write, revision check, untouched bytes preserved (text-level splice of property values, never re-serialisation), and refusal with `not_permitted` (`reason: file_open_in_kicad`, hint to close the sheet in KiCad; no override, owner ruling) when KiCad's lock file for that sheet exists. Hierarchies are walked from the given root sheet.
- **Project state.** Part evidence is kept in `<project dir>/.okm/part_evidence.json` (A-PRT-09).

---

## Toolset `parts`

### `download_jlcpcb_database`
- **Toolset:** parts · **Access:** external · **Board access class:** n/a · **Provider:** opt-in, default off (`OKM_ENABLE_JLCPCB`)
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint false, openWorldHint true
- **Purpose:** Build (or rebuild) the local JLCPCB catalogue by downloading a published parts feed and converting it into OKM's catalogue schema.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `force` | bool | no | false | Rebuild even when a valid catalogue already exists. |
  | `source` | enum `community_feed`\|`community_sqlite`\|`jlcpcb_api` | no | `community_feed` | `community_feed`: the kicad-jlcpcb-tools split-zip feed (base URL `OKM_JLCPCB_FEED_URL`, default the feed's public GitHub Pages location). `community_sqlite`: a single-file in-stock-only SQLite published by a community project (URL `OKM_JLCPCB_SQLITE_URL`; no default, `invalid_argument` if unset). `jlcpcb_api`: JLCPCB's official API (needs the three `OKM_JLCPCB_*` credentials; owner-scope, see notes). |
- **Output:** on refusal of an existing catalogue (not an error): `status: "already_exists"`, `path`, `size_bytes`, `part_count`, `snapshot_observed_at`. On build: `status: "built"`, `source`, `source_url`, `path`, `size_bytes`, `part_count`, `tier_counts: {basic, preferred, extended}` (sums to `part_count`), `in_stock_count`, `snapshot_observed_at` (feed Last-Modified or build date, ISO 8601, null if unknown), `age_days`, `stale` (age ≥ `OKM_JLCPCB_STALE_DAYS`, default 14), `downloaded_bytes`, `downloaded_chunks`, `warnings[]` (`stale_snapshot`; `partial_catalogue` for an API source that stopped early).
- **Side effects:** network downloads; builds the new catalogue in a temporary directory beside the destination; on success swaps it into place (old file renamed aside, new renamed in, old removed); on any failure the existing catalogue is left untouched and temporary files are removed. Interrupted downloads may leave resumable partial files in `<data dir>/open-kicad-mcp/jlcpcb/cache/`, deleted after a successful build.
- **Errors:** `network_error` (HTTP failure after retries; `status`, `url`); `invalid_argument` (feed integrity: chunk count outside 1..64, archive >1 GiB, archive not exactly one safe member, extracted DB >8 GiB, upstream table missing required columns (names them), zero parts; `community_sqlite` URL unset); `credentials_missing` (`jlcpcb_api` without credentials, `missing: [env names]`); `internal_error` (SQLite integrity check failed after build); `conflict` (another download is already building the catalogue).
- **KiCad versions:** n/a.
- **Aliases:** none.
- **Notes:** The catalogue uses OKM's own schema. A 7-Zip-packed source is not supported, because it needs an external archiver (owner question). Preferred parts are counted. Algorithm: A-PRT-01, A-PRT-02, A-PRT-03.
- **Scenarios:** SC-PRT-002 … SC-PRT-008.

### `get_jlcpcb_database_stats`
- **Toolset:** parts · **Access:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Report whether the local catalogue exists and how big and how old it is.
- **Input:** none.
- **Output:** missing: `{exists: false, path, note}`. Present: `{exists: true, path, size_bytes, schema_version, source, source_url, part_count, tier_counts{basic, preferred, extended}, in_stock_count, snapshot_observed_at, downloaded_at, age_days, stale}`. Foreign file: `{exists: true, valid: false, path, reason}` (not an error here, so callers can diagnose).
- **Side effects:** none.
- **Errors:** none for missing/foreign catalogue; `internal_error` if the file cannot be opened at all.
- **Aliases:** none.
- **Scenarios:** SC-PRT-001, SC-PRT-006.

### `search_jlcpcb_parts`
- **Toolset:** parts · **Access:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Search the local catalogue by free text and filters.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `query` | string | no | — | Split on whitespace into tokens; every token must occur (case-insensitive substring) in at least one of LCSC id, MPN, manufacturer, package, description, category, subcategory. All characters literal (`%`, `_`, `-`, `*`, quotes). Empty: no text filter. |
  | `category` | string | no | — | Case-insensitive substring of category or subcategory. |
  | `package` | string | no | — | Case-insensitive substring of package (`0603` matches `R0603`). |
  | `manufacturer` | string | no | — | Case-insensitive substring. |
  | `library_tier` | enum[] of `basic`,`preferred`,`extended` | no | all | |
  | `in_stock` | bool | no | true | Stock > 0. |
  | `min_stock` | int ≥0 | no | — | Overrides `in_stock` when given. |
  | `max_unit_price` | number | no | — | First-tier USD. |
  | `limit` | int 1..200 | no | 20 | |
- **Output:** `query`, `tokens[]`, `count`, `total_matches` (capped count, exact up to 10 000, else `10000+` with `total_capped: true`), `results: PartRecord[]` ordered per A-PRT-04 (exact LCSC/MPN match first, then tier basic→preferred→extended, then stock descending, then LCSC id ascending), `snapshot_observed_at`.
- **Side effects:** none.
- **Errors:** `not_found` (no catalogue); `invalid_argument` (foreign schema; ranges). Query errors are never swallowed as empty results.
- **Aliases:** none.
- **Notes:** Every query token must appear as a substring (AND semantics). Ordering is deterministic. There is no result cache field.
- **Scenarios:** SC-PRT-009, SC-PRT-010.

### `get_jlcpcb_part`
- **Toolset:** parts · **Access:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Full catalogue details of one LCSC part, with the price that applies at a build quantity.
- **Input:** `lcsc` (string, req), `quantity` (int ≥1, optional).
- **Output:** `part: PartRecord`, `applicable_tier: {min_qty, unit_price}|null` (highest tier with `min_qty ≤ quantity`; null if quantity is below the first tier, with warning `below_minimum_order`), `extended_price` (quantity × unit price, when quantity given), `stock_covers_quantity` (bool, when quantity given), `package_key` (normalised package, A-PRT-05), `footprint_hints[]` (KiCad stock footprint lib ids for recognised packages; may be empty), `tier_note`.
- **Side effects:** none.
- **Errors:** `invalid_argument` (malformed id; foreign schema); `not_found` (no catalogue; part not in catalogue, `what: lcsc_part`).
- **Aliases:** none.
- **Notes:** Local-only (the live JLCPCB lookup is an owner scope question). Ids are normalised before lookup, so lowercase ids match.
- **Scenarios:** SC-PRT-011.

### `suggest_jlcpcb_alternatives`
- **Toolset:** parts · **Access:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Suggest orderable alternatives, either for an existing LCSC part or for a value in a KiCad footprint, preferring Basic parts, low price and high stock.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `lcsc` | string | one of | — | Reference part: candidates share its package key and subcategory (or category when subcategory is empty), and value when one is parseable. |
  | `value` | string | one of (with `footprint`) | — | E.g. `100nF`, `10k`, `4.7uH`. |
  | `footprint` | string | with `value` | — | KiCad footprint lib id or name; mapped to a package key (A-PRT-05). |
  | `min_stock` | int ≥0 | no | 1 | Stock floor; below it a candidate is excluded and reported. |
  | `max_unit_price` | number | no | — | |
  | `limit` | int 1..50 | no | 5 | |
- **Output:** `reference: PartRecord|null`, `value_parsed: {magnitude, unit}|null`, `package_key`, `matched_packages[]` (catalogue package strings that matched the key), `alternatives[]: {part: PartRecord, rank, saving_percent|null (vs reference first-tier price; negative = more expensive, labelled as such)}`, `excluded[]: {lcsc, reason: low_stock|over_price|value_mismatch}` (at most 20), `ranking: "tier, unit_price asc, stock desc"`.
- **Side effects:** none.
- **Errors:** `invalid_argument` (neither form or both; unparseable value; footprint with no recognisable package, `reason: unknown_package`); `not_found` (catalogue; reference part).
- **Aliases:** none.
- **Notes:** Ranking is Basic > Preferred > Extended, then price, then stock. Candidates are selected and sorted in full before the list is cut. Algorithm A-PRT-06.
- **Scenarios:** SC-PRT-012, SC-PRT-013.

### `qualify_part`
- **Toolset:** parts · **Access:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Check candidate LCSC parts, in the caller's preference order, against an exact package, caller limits, and catalogue stock and price at the build quantity; return the first that qualifies and why each other one did not.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `candidates` | string[] (1..50) | yes | — | LCSC ids, preference order. |
  | `package` | string | yes | — | Package key or KiCad footprint lib id; compared as package keys (A-PRT-05), exact. |
  | `quantity` | int ≥1 | yes | — | Parts needed for the build. |
  | `value` | string | no | — | Required value (e.g. `100nF`); compared numerically with the value parsed from the description. |
  | `limits` | Limit[] | no | — | `{parameter: voltage|current|power|tolerance|temperature|capacitance|resistance|inductance|frequency, min?, max?}` (SI base units; tolerance in percent). |
  | `max_unit_price` | number | no | — | At the applicable tier for `quantity`. |
  | `allowed_tiers` | enum[] | no | all | |
  | `stock_margin` | number ≥1 | no | 1.0 | Stock must be ≥ quantity × margin. |
- **Output:** `qualified: {lcsc, part: PartRecord, applicable_tier, extended_price}|null`, `results[]` (one per candidate, input order): `{lcsc, status: qualified|rejected|uncheckable|not_found, checks[]: {check: exists|package|value|limit:<parameter>|stock|price|tier, outcome: pass|fail|unknown, expected, actual}, reasons[]}`, `snapshot_observed_at`. A candidate is `uncheckable` when no check failed but at least one is `unknown` (e.g. a voltage rating not stated in the description); uncheckable candidates never qualify.
- **Side effects:** none.
- **Errors:** `invalid_argument` (malformed ids, limits, package); `not_found` (no catalogue). No candidate qualifying is a success with `qualified: null`.
- **Aliases:** none.
- **Algorithm:** A-PRT-07.
- **Scenarios:** SC-PRT-020.

### `get_datasheet_url`
- **Toolset:** parts · **Access:** read · **Board access class:** n/a · **Provider:** opt-in, default off (`OKM_ENABLE_LCSC` (for source `lcsc_api` only))
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint true
- **Purpose:** Find a datasheet URL (and LCSC product page) for an LCSC id or MPN.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `lcsc` | string | one of | — | |
  | `mpn` | string | one of | — | Exact, case-insensitive match against catalogue MPNs. |
  | `sources` | enum[] of `catalogue`,`lcsc_pattern`,`lcsc_api` | no | `["catalogue","lcsc_pattern"]` | Tried in order; first hit wins. `lcsc_pattern` and `lcsc_api` need an LCSC id (from input or from an MPN catalogue hit). `lcsc_api` is the only network source. |
- **Output:** `datasheet_url|null`, `source` (which source answered, or null), `lcsc` (canonical, when known), `mpn`, `product_url|null` (LCSC product page by its public URL pattern), `verified` (true only for `catalogue` and `lcsc_api`; pattern URLs are constructed, not checked), `tried[]: {source, outcome: hit|miss|error|skipped, note}`. A miss everywhere is success with `datasheet_url: null`.
- **Side effects:** `lcsc_api` makes one HTTPS request.
- **Errors:** `invalid_argument` (neither input; malformed id; unknown source). Catalogue absence is a `miss` with note, not an error. Network failures are recorded in `tried`.
- **Aliases:** none.
- **Notes:** Several sources are supported; network use is opt-in. Algorithm A-PRT-08.
- **Scenarios:** SC-PRT-014.

### `enrich_datasheets`
- **Toolset:** parts · **Access:** write-file · **Board access class:** n/a · **Provider:** opt-in, default off (`OKM_ENABLE_LCSC` (for source `lcsc_api` only))
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint true
- **Purpose:** Fill the `Datasheet` field of placed schematic symbols that carry an LCSC number. **Decision: this tool writes the Datasheet fields into the schematic files** (it does not merely cache URLs).
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | — | Root `.kicad_sch`. |
  | `include_subsheets` | bool | no | true | Walk the hierarchy from this sheet. |
  | `overwrite_existing` | bool | no | false | Also replace non-placeholder Datasheet values. Placeholders: empty, `~`, `${DATASHEET}`-style unresolved variables. |
  | `lcsc_property` | string | no | `LCSC` | Property name holding the LCSC id (exact, case-sensitive). |
  | `sources` | as `get_datasheet_url` | no | `["catalogue","lcsc_pattern"]` | |
  | `dry_run` | bool | no | true | Plan/apply. |
  | `expected_plan_revision` | string | cond. | — | Required when applying. |
- **Output:** `schematic`, `sheets[]` (files examined), `dry_run`, `plan_revision`, `counts: {updated|would_update, already_set, no_lcsc, invalid_lcsc, no_datasheet_field, lookup_miss}`, `items[]: {sheet, reference, unit, uuid, lcsc, old_value, new_value, source, action: update|skip, reason?}`, `lcsc_ids_found`, `datasheets_enriched` (counted from read-back after apply), `revisions: {sheet: revision}`, `changed`, `warnings[]`.
- **Side effects:** on apply, each target Datasheet value is replaced in place (text splice; all other bytes, including the embedded `lib_symbols` cache, untouched); files rewritten only when they change; each sheet written with a guarded atomic write. URL lookups happen once per distinct id. Symbols with no Datasheet property are counted, not given one.
- **Errors:** `not_found` (schematic); `stale_target` (a symbol has more than one LCSC or Datasheet property, missing UUID, or the plan revision is stale: nothing written); `not_permitted` (KiCad lock file on any sheet to be written, `reason: file_open_in_kicad`); `conflict` (revision change); `outcome_uncertain` (a multi-sheet apply failed after some sheets were written; lists them). Dry runs are never refused for open documents.
- **KiCad versions:** placed-symbol detection is structural, so KiCad 7 one-line and KiCad 8+ multi-line layouts both work; files keep their format version.
- **Aliases:** none.
- **Notes:** The tool writes the fields. It refuses ambiguous symbols, splices bytes in place, reports counts and walks the hierarchy. Algorithm A-PRT-08.
- **Scenarios:** SC-PRT-015 … SC-PRT-019.

### `set_part_selection`
- **Toolset:** parts · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Record a sourcing decision: after catalogue checks, write Manufacturer, MPN and LCSC onto every unit of one placed symbol and append dated evidence of the checks to the project's part-evidence file.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | — | Root `.kicad_sch` of the project. |
  | `reference` | string | yes | — | Designator (e.g. `C12`). |
  | `lcsc` | string | yes | — | |
  | `mpn`, `manufacturer` | string | no | from catalogue | Must equal the catalogue values (case-insensitive) when given. |
  | `quantity` | int ≥1 | no | instance count of the symbol | Stock check quantity. |
  | `check_value` | bool | no | true | Compare the symbol's Value numerically with the part's parsed value when both parse. |
  | `replace_existing` | bool | no | false | Allow replacing different non-empty MPN/LCSC/Manufacturer (or other part-number fields) already on the symbol. |
  | `allow_shared_sheet` | bool | no | false | Allow when the symbol sits in a sheet instantiated more than once (fields are shared by all instances). |
  | `record_only` | bool | no | false | Append evidence without writing fields (allowed while the schematic is open in KiCad). |
  | `property_names` | {mpn, manufacturer, lcsc} | no | `MPN`, `Manufacturer`, `LCSC` | Field names to write. |
  | `note` | string | no | — | Free text stored in the evidence. |
  | `expected_revision` | string | no | — | Of the sheet holding the symbol. |
- **Output:** `reference`, `sheet`, `units_written`, `fields: {name: value}` (read back), `checks[]` (as `qualify_part` checks: exists, stock, package, value, existing_part_numbers), `evidence_path`, `evidence_id`, `revision`, `changed`.
- **Side effects:** on success writes the three fields on every unit of the symbol (adding hidden properties where absent, updating in place otherwise) and appends one record to `<project dir>/.okm/part_evidence.json` (A-PRT-09; created with its folder if missing, written atomically). Any failed check writes nothing (neither fields nor evidence).
- **Errors:** `not_found` (schematic, reference, catalogue, part); `plan_blocked` (`reasons`: `package_mismatch` (footprint package key ≠ part package key), `value_mismatch`, `insufficient_stock`, `existing_part_numbers_differ`, `mpn_mismatch`); `ambiguous_target` (reference matches several symbols, or shared sheet without `allow_shared_sheet`); `conflict` (lock file present and not `record_only`; revision mismatch); `invalid_argument`.
- **KiCad versions:** none specific; files keep their version.
- **Aliases:** none.
- **Notes:** The evidence format is defined in A-PRT-09. The tool lives here because its checks are catalogue checks.
- **Scenarios:** SC-PRT-021, SC-PRT-022, SC-PRT-023.

---

## Toolset `parts_online`

### `search_parts_registry`
- **Toolset:** parts_online · **Access:** external · **Board access class:** n/a · **Provider:** opt-in, default off (`OKM_ENABLE_PARTS_REGISTRY`)
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint true
- **Purpose:** Look for an existing, verified KiCad part (symbol, footprint, 3D model) in an open parts registry before generating a custom one.
- **Input:** `query` (string, req; split into whitespace tokens, all must occur case-insensitively in name, id, keywords, family, category or manufacturer), `category` (string, optional; substring of category or family), `verified_only` (bool, default false), `limit` (int 1..100, default 10).
- **Output:** `registry` (base URL), `parts_searched`, `count`, `total_matches`, `truncated`, `results[]: {id, name, category, family, manufacturer, verified, pin_count|null, has_symbol, has_footprint, has_3d_model, page_url|null}` ordered: exact id/name match, verified first, then name. Empty result includes a hint that generating a custom part is the fallback.
- **Side effects:** GET `<base>/parts.json` (index cached in memory for 10 minutes, keyed by base URL; size cap 20 MiB).
- **Errors:** `credentials_missing` (`OKM_PARTS_REGISTRY_URL` unset; `missing: ["OKM_PARTS_REGISTRY_URL"]`; there is no default registry); `network_error` (HTTP/timeout, naming the base URL); `invalid_argument` (index not in the expected shape).
- **Aliases:** none.
- **Notes:** There is no built-in default base URL. Matching is token AND, not whole-string substring. Registry protocol: A-PRT-10.
- **Scenarios:** SC-PRT-024, SC-PRT-025.

### `get_registry_part`
- **Toolset:** parts_online · **Access:** external · **Board access class:** n/a · **Provider:** opt-in, default off (`OKM_ENABLE_PARTS_REGISTRY`)
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint true
- **Purpose:** Full registry record of one part: description, licence, datasheet, provenance, parameters and downloadable files.
- **Input:** `id` (string, req).
- **Output:** `id`, `name`, `description`, `license` (`unknown` if absent), `datasheet_url|null`, `files[]: {kind: footprint|symbol|model_3d|other, url, allowed: bool (passes the asset host rule)}`, `provenance: {…}`, `parameters: {…}`, `registry`.
- **Side effects:** GET `<base>/parts/<url-encoded id>.json` (20 MiB cap).
- **Errors:** `credentials_missing` (registry not configured); `not_found` (HTTP 404); `network_error`; `invalid_argument` (bad record shape).
- **Aliases:** none.
- **Scenarios:** SC-PRT-025.

### `download_registry_part`
- **Toolset:** parts_online · **Access:** external · **Board access class:** n/a · **Provider:** opt-in, default off (`OKM_ENABLE_PARTS_REGISTRY`)
- **Annotations:** readOnlyHint false, destructiveHint false (true with `overwrite`), idempotentHint true, openWorldHint true
- **Purpose:** Download one file (footprint, symbol library or 3D model) of a registry part into a directory, safely.
- **Input:** `id` (string, req), `format` (enum `kicad_mod`|`kicad_sym`|`step`, req), `dest_dir` (string, req; must already exist), `overwrite` (bool, default false).
- **Output:** `id`, `format`, `source_url`, `path`, `bytes`, `license`, `next_steps` (e.g. for `kicad_mod`, call `register_footprint_library` on the containing `.pretty` if needed).
- **Side effects:** writes one file into `dest_dir` (temporary sibling then rename). Does not register libraries.
- **Errors:** `not_found` (`dest_dir` missing or not a directory, checked before any network call; part; requested kind absent, listing kinds present); `plan_blocked` (asset host not allowed, `reasons` naming the host and `OKM_PARTS_REGISTRY_ASSET_HOSTS`); `invalid_argument` (file larger than 50 MiB by Content-Length or actual size); `conflict` (target exists, not `overwrite`); `credentials_missing`; `network_error`; `path_not_allowed`.
- **Aliases:** none.
- **Notes:** No silent overwrite. Safety rules A-PRT-10.
- **Scenarios:** SC-PRT-026, SC-PRT-027.

### `digikey_test_connection`
- **Toolset:** parts_online · **Access:** external · **Board access class:** n/a · **Provider:** opt-in, default off (`OKM_ENABLE_DIGIKEY`)
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint true
- **Purpose:** Verify the Digi-Key credentials and locale by obtaining a token and running a one-result keyword search for a fixed, common part number.
- **Input:** `locale` (object `{site?, language?, currency?}`, optional; missing fields fall back to `OKM_DIGIKEY_LOCALE_SITE` / `_LANGUAGE` / `_CURRENCY`, then `US`, `en`, `USD`).
- **Output:** `ok: true`, `locale` (as sent), `products_returned`, `token_expires_in_s`.
- **Side effects:** one token request (unless cached) and one search.
- **Errors:** `credentials_missing` (env unset: `missing: [OKM_DIGIKEY_CLIENT_ID, OKM_DIGIKEY_CLIENT_SECRET]`; values shorter than 4 characters; HTTP 401 at token time: `reason: rejected`, hint that a production app with Product Information v4 access is needed); `network_error` (unreachable, 429 after retry, 5xx); `external_tool_failed` (404 explained as locale headers rejected, naming the locale sent).
- **Aliases:** none.
- **Algorithm:** A-PRT-11.
- **Scenarios:** SC-PRT-028, SC-PRT-030, SC-PRT-031.

### `digikey_search_parts`
- **Toolset:** parts_online · **Access:** external · **Board access class:** n/a · **Provider:** opt-in, default off (`OKM_ENABLE_DIGIKEY`)
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint true
- **Purpose:** Keyword search of Digi-Key's product catalogue (Digi-Key number, MPN or parametric phrase) with live stock, pricing and lifecycle.
- **Input:** `keywords` (string, req, trimmed non-empty), `limit` (int, default 10, clamped 1..50), `offset` (int ≥0, default 0), `prefer_packaging` (enum `TR`|`CT`|`DKR`, optional), `locale` (as above).
- **Output:** `keywords`, `exact_matches`, `products_count`, `products[]: {mpn, manufacturer, digikey_part_number (of the chosen variation), packaging, description, status_id, status (localised text), active, quantity_available, unit_price, marketplace, datasheet_url, product_url, parameters[]: {name, value}, variations[]: {digikey_part_number, packaging, minimum_order_quantity, pricing[]: {quantity, unit_price}}}`, `locale`.
- **Side effects:** network requests.
- **Errors:** as `digikey_test_connection`; `invalid_argument` (empty keywords).
- **Aliases:** none.
- **Scenarios:** SC-PRT-028 … SC-PRT-031.

### `digikey_check_library_availability`
- **Toolset:** parts_online · **Access:** external · **Board access class:** n/a · **Provider:** opt-in, default off (`OKM_ENABLE_DIGIKEY`)
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint true
- **Purpose:** Sweep a symbol library and report the Digi-Key lifecycle and stock state of each symbol's part.
- **Input:** `library` (string, req; `.kicad_sym`, `.kicad_symdir` or nickname), `project` (optional, for nickname resolution), `symbols` (string[], optional; exact names), `max_symbols` (int, default 25, minimum 1, maximum 500), `search_by_mpn_first` (bool, default false), `prefer_packaging`, `locale`.
- **Output:** `library`, `checked`, `truncated`, `aborted: string|null`, `errors`, `counts: {state: n}`, `needs_attention[]` (symbols whose state is not `available`), `results[]: {symbol, state: available|inactive|no_stock|not_orderable|not_found|no_part_number|error, search_term, searched_by: mpn|supplier_part_number|both (when the two are equal), message?, digikey_part_number?, mpn?, manufacturer?, status?, status_id?, quantity_available?, unit_price?}`, `outcome` (`complete` | `partial` when some rows errored | `failed` when all did).
- **Side effects:** network requests; at most `max_symbols` symbols checked.
- **Errors:** `credentials_missing` (checked before reading the library); `not_found` (library); `invalid_argument` (root is not `kicad_symbol_lib`, naming the root found); `network_error` only when every checked row failed (`outcome: failed`); five consecutive errors stop the sweep (`aborted` says how many were left).
- **Aliases:** none.
- **Algorithm:** A-PRT-12.
- **Scenarios:** SC-PRT-032, SC-PRT-033.
