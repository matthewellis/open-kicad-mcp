# open-kicad-mcp — project decisions

The project's standing decisions, first set on 2026-12-16. Findings and smaller choices made while building the server are in `docs/decision-log.md`.

## Licence
- **Apache-2.0** for all code, docs and specs in the repository.
- Every source file carries an SPDX header: `SPDX-License-Identifier: Apache-2.0`.
- Copyright holder: "The open-kicad-mcp contributors".
- Third-party dependencies must have Apache-2.0-compatible licences (MIT, BSD, Apache-2.0, ISC, PSF, MPL-2.0 used unmodified). No GPL/AGPL runtime dependencies are bundled. KiCad itself is invoked as an external program or through its public Python/IPC APIs, never vendored.
- **kicad-python** is MIT-licensed, so it is compatible with Apache-2.0.
- **LGPL dependencies: allowed, unmodified only.**
  - An LGPL library may be a runtime dependency only if it is unmodified and separately installed (not vendored or patched). Example: CairoSVG.
  - GPL and AGPL stay excluded.
  - Still prefer a permissive library when it does the job equally well.
- **Approved optional dependencies:** ezdxf, Pillow, segno, pyodbc, matplotlib, and ngspice as an external program.

## Protocol
- Target **MCP specification 2026-07-28** (the stateless request/response revision) from the first release.
  - No reliance on a protocol-level session or initialize handshake for correctness; every request must be self-contained.
  - Server-side state such as an "open project" must be explicit: passed as a parameter or held in a resource or handle the client sends back, never implied by connection lifetime.
  - Follow the 2026-07-28 authorization rules for HTTP transport, and support stdio for local clients.
  - Use only non-deprecated features of that revision. Older clients may be supported only through the SDK's own compatibility layer.
- **Tool visibility:** follow MCP's own recommendation. `tools/list` returns every tool the mode allows, in a fixed order, on every transport. `OKM_EAGER_TOOLSETS=0` opts in to the small starter kit.

## Language / runtime
- **Python**, using the official MCP Python SDK **v2** (pinned to an exact version until v2 is the default release).
- KiCad access through public interfaces only: the KiCad IPC API (kicad-python), `kicad-cli`, and direct reading and writing of KiCad's documented S-expression file formats.

## KiCad version support
- **Baseline: KiCad 10.** Development, the default file-format versions written, and the oracles (`kicad-cli` ERC/DRC/netlist) all target 10.x.
- **KiCad 9: supported.**
  - Files: read 9-format files, and write back in the version the file was opened with; never silently upgrade a user's file.
  - IPC: use the 9.x IPC API where it differs from 10.
  - Features that need 10 return a clear "requires KiCad 10" error.
- **KiCad 11: forward-compatible, best effort.** KiCad 11 is not yet a stable release, so this is tested against nightly builds.
  - Unknown S-expression tokens and newer format versions are kept unchanged on round-trip, never dropped.
  - IPC capability is detected at runtime, not by checking the version number.
- **Version handling lives in one adapter layer** (file-format version table and IPC capability probe), never scattered through tool code.
- On KiCad 9 and 10, the IPC API covers only the PCB editor (with the GUI running), so all schematic work is file and kicad-cli based. KiCad 11 widens the API; the capability probe detects it.
- `kicad-cli` changed between 9 and 10 (for example, `-o` became a directory for several exports, and single-file Gerber export was removed). The CLI adapter keeps a per-version command table.

## Scope
- **GUI driver and `reload_server`: excluded.**
  - The tools that drive KiCad's window menus are not built.
  - `reload_server` (the server replacing its own process) is not built.
  - They are recorded in the coverage table as `excluded`. KiCad 11's IPC API is the intended replacement.
- **`run_editor_action`: ship it, view-only.** Use the IPC API only, with an allow-list of non-destructive view actions.
- **Undo: a tool.** `undo_last_edit` (project domain) reverts the most recent open-kicad-mcp edit to a project, or the last N edits, using the edit journal and backups.
  - It refuses if a file changed outside open-kicad-mcp since that edit, or if KiCad holds the file open.
  - It returns the files restored.
- **Online parts and sourcing services: none enabled by default.**
  - By default the server makes no network calls.
  - Every provider (JLCPCB/LCSC catalogue, Digi-Key, the parts registry and the others in the spec) is an opt-in plug-in that turns on only through explicit `OKM_*` configuration and credentials.
  - The provider framework and the offline/local-catalogue features are part of the core.
- **Freerouting: the CLI first, the API later.**
  - The command-line DSN to SES round trip is supported, using a local Java install or a configured container runtime.
  - The headless job API comes later.
  - Freerouting is never bundled, because it is GPL: it is invoked only as an external program.
- **Guidance content: a Claude Code plugin with skills.**
  - `plugin/` ships skills for open-kicad-mcp (schematic, PCB, review, manufacture) and can carry client-neutral MCP prompts.
  - It is built after the tools it describes are stable.

## File safety
- **Writing files KiCad has open: refuse, use IPC.**
  - While KiCad holds a file (lock file or IPC shows it open), tools must not write that file on disk.
  - Where the KiCad IPC API covers the change (the PCB on 9/10, and more on 11 when the capability probe finds it), make the change through IPC.
  - Otherwise return `not_permitted`, with a hint telling the user to close the file in KiCad.
  - There is no override setting.
- **Backups: on by default.**
  - Before any destructive write, put a timestamped copy in the per-user data folder (platformdirs), outside the project.
  - Pruned automatically by age and count.
  - Can be turned off with an `OKM_*` setting.
- **Per-project data: `.okm/` in the project.**
  - Preferences, requirements, part evidence, CPL corrections and edit journals live in `<project>/.okm/`.
  - Large binary artefacts (render snapshots, visual baselines) go to the per-user data folder, keyed by project.

## Spec defaults
- Placement and optimiser constants are derived from public sources (OQ-31).
- The schematic viewer delegates to a configured command or the OS handler (OQ-06).
- Eagle import goes through kicad-cli first. An in-house converter comes later (OQ-07).
- Other [Design] items in `docs/spec/05-open-questions.md` take the spec's stated assumption, recorded in `docs/decision-log.md` as each is implemented. [Verify] items are settled by tests.
- **Standards tables (OQ-75): transcribe them.**
  - Numeric tables from IPC-2221B, IPC-6012, IPC-7351B and MIL-STD-889 may be transcribed.
  - They live only in a separate data directory, `src/open_kicad_mcp/data/standards/`. Use one file per standard, with a header stating the source, edition and table numbers, so the data can be removed or replaced as a unit.
  - Code reads them through one loader. Users can override any table with their own file.
  - Don't copy the standards' prose.
- **OQ-76 to OQ-85 take the spec's stated assumption:**
  - IPC-2152 uses a published curve fit, with the citation.
  - `set_kicad_settings` stays strict.
  - HyperLynx export stays experimental.
  - Tuning patterns fall back to grouped tracks.
  - Schematic import is Eagle-only for now.
  - Font ratios are calibrated against kicad-cli output.
  - `initialize_library_tables` backs up to the per-user backup folder, not beside the global table, to match the backups decision.
  - `remove_design_guideline` is a small tool alongside the other design-guideline tools.

## Testing
- **Fixtures.** All fixture projects are created fresh for open-kicad-mcp: generated by the test fixture generator or the harness, or drawn by hand under Apache-2.0. Third-party designs are never copied into the repository (see `docs/real-world-testing.md`).
- **Never reach the user's live KiCad.**
  - Every harness run and test gets its own KiCad instance with its own config dir and IPC socket path.
  - IPC socket discovery env vars point only at sandboxed sockets.
  - The harness and the test suite refuse to start if they would attach to a KiCad that they didn't launch.
- **KiCad's own tools are the oracles.** Results are checked against `kicad-cli` (ERC and DRC reports, netlist export, BOM and plots) and a private, sandboxed KiCad, compared semantically: net membership as sets of (reference, pin), violation counts by type, and files parsed as S-expressions with UUIDs, timestamps, ordering and float formatting ignored and positions compared within a tolerance (default 0.001 mm).
- **The scenario harness** (`harness/`) runs the server as a black box over MCP stdio, under OS-level isolation, against the scenarios in `harness/scenarios/`. Each case runs in a throwaway copy of its fixture.
- **CI** runs against KiCad 9 on every push, against KiCad 10 when started by hand, and against a KiCad 11 nightly build daily and when started by hand, without failing the workflow (decision log, "KiCad 9 support restored" and "KiCad 11 nightly in CI").
