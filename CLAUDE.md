# open-kicad-mcp: instructions for Claude

open-kicad-mcp is a KiCad MCP server written in Python (Apache-2.0, MCP 2026-07-28). The spec in `docs/spec/` is the contract for tool behaviour.

## Start here
- Read `docs/development.md`, then `docs/DECISIONS.md`, then the spec files for the toolset you are changing.
- If the spec is unclear, make a sensible decision and log it in `docs/decision-log.md`.

## KiCad safety
- Never connect to or modify a KiCad you did not launch.
- All KiCad-backed tests and harness runs use the sandbox fixture, with a private config dir and IPC socket.

## Working rules
- Every source file starts with `# SPDX-License-Identifier: Apache-2.0`.
- Commit on branches and merge locally. **Never push to `main`/`master`, or create a remote, without the owner's explicit confirmation each time.**
- Tooling:
  - `uv sync --all-extras`
  - `uv run pytest`
  - `uv run pytest -m kicad`
  - `uv run ruff check . && uv run ruff format --check . && uv run pyright`
