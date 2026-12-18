# open-kicad-mcp

An open-source [Model Context Protocol](https://modelcontextprotocol.io) server for [KiCad](https://www.kicad.org). AI assistants can use it to work on schematics, PCBs, libraries, verification and manufacturing outputs.

> **Status: alpha.** All 415 tools in the spec are implemented and tested against KiCad 10. Tool interfaces may still change before 1.0.

## Design
- **MCP 2026-07-28** (the stateless revision) from the start, on the official Python SDK v2, over stdio and streamable HTTP.
- **KiCad 10** is the baseline. KiCad 9 support is planned, and KiCad 11 will be supported on a best-effort basis.
- KiCad is reached only through its public interfaces: the IPC API (kicad-python), `kicad-cli`, and its documented file formats.
- **File safety:** atomic writes and backups. A file is never silently upgraded to a newer format, and unknown content is kept on round-trip.
- **Coverage:** the aim is to cover every KiCad feature that can be automated. See `docs/kicad-feature-inventory.md` and `docs/coverage.md`.
- Written from scratch in Python and licensed under **Apache-2.0**.

## Quick start (development)
```sh
uv sync
uv run open-kicad-mcp            # stdio
uv run open-kicad-mcp --transport http --port 8765
```

Example client entry:
```json
{ "mcpServers": { "kicad": { "command": "uvx", "args": ["open-kicad-mcp"] } } }
```

## Documentation
- [docs/development.md](docs/development.md): architecture, how tools are built, testing and the KiCad sandbox.
- [CONTRIBUTING.md](CONTRIBUTING.md): licensing rules for contributions, and continuous integration.
- [docs/DECISIONS.md](docs/DECISIONS.md) and [docs/decision-log.md](docs/decision-log.md): project decisions.
- [docs/spec/](docs/spec/): the functional specification of every tool.
- [docs/real-world-testing.md](docs/real-world-testing.md): tests against public KiCad designs.

## Licence
Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE). KiCad is a trademark of the KiCad project, and this project is not affiliated with it.
