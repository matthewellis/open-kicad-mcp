# open-kicad-mcp

An open-source [Model Context Protocol](https://modelcontextprotocol.io) (MCP) server for [KiCad](https://www.kicad.org). With it, an AI assistant such as Claude, ChatGPT/Codex, Gemini or Copilot can read and edit a KiCad project: schematics, PCB layout and routing, symbol and footprint libraries, ERC and DRC, and fabrication outputs.

> **Status: alpha.** All 416 tools in the spec are implemented and tested against KiCad 10. Tool interfaces may still change before 1.0, and the package is not yet on PyPI (install it from a clone, as shown below).

## Examples

Claude built both boards through open-kicad-mcp, each from a one-paragraph brief. It drew the schematic, placed and routed the parts, poured ground and exported the fabrication files. For both boards, KiCad's checks found no ERC or DRC errors, no unrouted nets, and no mismatch between schematic and board.

| Board | 3D view | Copper and silkscreen, top |
|---|---|---|
| **USB-C to 3.3 V breakout** ([brief](harness/prompt_eval/briefs/ldo-breakout.toml)): 30 × 20 mm, AMS1117 regulator, power LED, 4-pin header, ground pour on both layers. 41 tool calls, under 6 minutes. | ![3D render of the LDO breakout board](docs/images/ldo-breakout-3d.png) | ![Top copper of the LDO breakout board, with the ground pour](docs/images/ldo-breakout-copper.png) |
| **555 LED blinker kit** ([brief](harness/prompt_eval/briefs/led-blinker.toml)): 50 × 40 mm, through-hole parts, about 1 Hz, 9 V screw terminal, four M3 holes, ground pour on the bottom. 52 tool calls, about 6 minutes. | ![3D render of the 555 LED blinker board](docs/images/led-blinker-3d.png) | ![Top copper of the 555 LED blinker board](docs/images/led-blinker-copper.png) |

The pictures come straight from `kicad-cli`. The runs are [prompt evaluations](harness/prompt_eval/README.md), which build designs from briefs and score them. The reviewer rated both boards 7/10: the boards are sound, but the schematics are still untidy (some labels overlap), and that's being worked on.

## Why use open-kicad-mcp

Assistants are good at the reasoning parts of electronics design (choosing parts, checking a circuit) and at the tedious, error-prone edits. An MCP server lets them do that work in KiCad directly. There is more than one way to connect an assistant to KiCad, though, and a design file is not something to experiment on. Before you trust any KiCad MCP server with a real project, ask it the questions below. Each answer for this project points to where you can check it.

| Question | open-kicad-mcp | Where to check |
|---|---|---|
| Does it cover the whole design, or only the board? | Schematics, hierarchy, libraries, PCB, routing, ERC/DRC and fabrication outputs: 416 tools. It works through `kicad-cli` and KiCad's file formats, and through KiCad's IPC API when the PCB editor is open, so it doesn't need KiCad running. | [docs/spec/](docs/spec/) |
| Is coverage measured, or only claimed? | Each of the 591 automatable features in a KiCad feature inventory maps to a tool or to a recorded exclusion with its reason. CI fails if anything is unaccounted for. | [docs/coverage.md](docs/coverage.md), `scripts/check_coverage.py` |
| Is its output checked against KiCad, or against itself? | Against KiCad: kicad-cli ERC, DRC and netlist export, plus a private, sandboxed KiCad. KiCad's demo designs were rebuilt from scratch through the tools: all 11 with a schematic have equivalent netlists, and their copper matches within 1 µm. | [docs/rebuild-scorecard.md](docs/rebuild-scorecard.md) |
| What happens to a file KiCad has open? | It is never written behind KiCad's back. The change goes through KiCad's API, or the tool refuses and says what to close. | [docs/DECISIONS.md](docs/DECISIONS.md) "File safety" |
| Can a bad edit be undone? | Every write is atomic, a backup is taken before any destructive change, and `undo_last_edit` reverts the server's own edits. Stale edits are refused by revision, and large changes are shown as a plan first. | [docs/development.md](docs/development.md) "How writes work" |
| Will it upgrade or mangle my files? | No. A file is never written in a newer format than it was read in. Unknown content is kept, and untouched files round-trip byte for byte. A runner checks this against public KiCad projects. | [docs/real-world-testing.md](docs/real-world-testing.md) |
| What can it reach beyond my project? | Only folders you allow (`OKM_ALLOWED_ROOTS`). It makes no network calls unless you turn a provider on. `OKM_MODE=readonly` or `manufacturing` hides every editing tool. | [Configuration](#configuration) |
| Is it current with MCP? | Built on the stateless MCP revision (2026-07-28) and the official Python SDK, over stdio and Streamable HTTP. Older clients are served through the SDK's compatibility layer. | [docs/DECISIONS.md](docs/DECISIONS.md) "Protocol" |
| Can I use and ship it freely? | Apache-2.0, with only permissive runtime dependencies (LGPL only if unmodified and installed separately). It is written from scratch against KiCad's public interfaces. | [LICENSE](LICENSE), [docs/DECISIONS.md](docs/DECISIONS.md) "Licence" |

**Working with files open in KiCad.** With the board open in KiCad's PCB editor and the KiCad API turned on, about 90 PCB tools edit the live board, and you see each change in KiCad as it happens. KiCad 10 has no API for the schematic editor, so schematic edits need the schematic closed in KiCad. The PCB editor can stay open, except for the few edits that also change project settings. Live schematic editing is planned for KiCad 11, whose API adds it ([evaluation](docs/live-editing-evaluation.md)).

## Requirements

- **KiCad 10**, including `kicad-cli`, installed in the usual place or on `PATH`. KiCad 9 support is planned; KiCad 11 is supported on a best-effort basis.
- **Python 3.11+** and **[uv](https://docs.astral.sh/uv/)**.
- Optional: to edit a board live while it is open in KiCad, turn on **Enable KiCad API** in KiCad's preferences, on the **Plugins** page (on macOS: **KiCad → Settings… → Plugins**). Without it, the server works on the saved files.

## Install

```sh
git clone https://github.com/matthewellis/open-kicad-mcp.git
cd open-kicad-mcp
uv tool install .              # puts `open-kicad-mcp` on your PATH
open-kicad-mcp doctor          # checks that KiCad, kicad-cli and the API can be found
```

`uv tool dir --bin` prints where the command was installed (usually `~/.local/bin`). Desktop apps often don't see your shell's `PATH`, so give them the full path, for example `/Users/you/.local/bin/open-kicad-mcp`.

To run straight from the clone without installing, use `uv run --directory /path/to/open-kicad-mcp open-kicad-mcp` as the command in any of the client entries below.

## Connect your AI tool

Every client starts the server the same way: it runs `open-kicad-mcp`, which talks MCP over stdio. Only the place you put that command differs. Restart or reload the client after editing its config.

### Claude Code

```sh
claude mcp add kicad --scope user -- open-kicad-mcp
```

`claude mcp list` shows whether it connected. Claude Code defers tool definitions and searches them as needed, so the full tool list works well there.

**Skills (optional, recommended).** [`plugin/`](plugin/) is a Claude Code plugin with skills that teach a safe design flow: `kicad-basics`, `kicad-schematic`, `kicad-pcb`, `kicad-review` and `kicad-manufacture`. Until the package is published, edit `plugin/.mcp.json` so its command is `open-kicad-mcp` (args `["serve", "--transport", "stdio"]`), then start Claude Code with `claude --plugin-dir /path/to/open-kicad-mcp/plugin`. If you use the plugin, you can skip the `claude mcp add` step: the plugin starts the server itself.

### Claude Desktop

Edit `claude_desktop_config.json` (macOS: `~/Library/Application Support/Claude/`, Windows: `%APPDATA%\Claude\`, Linux: `~/.config/Claude/`), or open it from **Settings → Developer → Edit Config**:

```json
{
  "mcpServers": {
    "kicad": { "command": "/Users/you/.local/bin/open-kicad-mcp" }
  }
}
```

### OpenAI Codex CLI

```sh
codex mcp add kicad -- open-kicad-mcp
```

Or add it to `~/.codex/config.toml`:

```toml
[mcp_servers.kicad]
command = "open-kicad-mcp"
```

### Gemini CLI

Google replaced Gemini CLI with Antigravity CLI in June 2026. Existing Gemini CLI installs read MCP servers from `~/.gemini/settings.json` (or `.gemini/settings.json` in a project):

```json
{
  "mcpServers": {
    "kicad": { "command": "open-kicad-mcp" }
  }
}
```

For Antigravity CLI, see its own documentation.

### VS Code (GitHub Copilot)

Run **MCP: Add Server** from the Command Palette, or add a `.mcp.json` file at the root of your workspace:

```json
{
  "mcpServers": {
    "kicad": { "type": "stdio", "command": "open-kicad-mcp" }
  }
}
```

The older `.vscode/mcp.json` file, with a top-level `servers` key, is deprecated.

### Other clients

Most other MCP clients, including Cursor and Windsurf, take a JSON entry of this shape under an `mcpServers` key. Check the client's documentation for where its config file lives.

```json
"kicad": { "command": "open-kicad-mcp" }
```

### ChatGPT and other web apps

OpenAI's MCP support connects to a server by URL over the internet. This server runs on your machine and its HTTP transport listens only on localhost, so that setup isn't covered here.

### If your client struggles with 416 tools

By default the server lists every tool. Some clients cap the number of tools they accept (VS Code's Local agent, for example, stops at 128 tools per request), or choose tools less well when there are hundreds. For those, start with the small starter kit instead:

```json
"kicad": { "command": "open-kicad-mcp", "env": { "OKM_EAGER_TOOLSETS": "0" } }
```

The assistant then sees 34 tools: project and config work, plus meta-tools such as `list_toolsets`, `search_tools` and `load_toolset` to bring in schematic, PCB, routing or export tools when it needs them.

## Using it

Ask in plain language and give the project path, for example:

- "Open `~/projects/amp/amp.kicad_pro` and summarise the schematic: power rails, ICs and any unconnected pins."
- "Add a 100 nF decoupling capacitor to each VCC pin of U3 and wire it to GND."
- "Run ERC and DRC and explain each violation."
- "Place the footprints on the board, route the power nets, then refill the zones."
- "Check the design is ready for JLCPCB and export the manufacturing package."

Good habits: keep the project under git, let the assistant show a plan (dry run) before large edits, and either close a file in KiCad or enable the KiCad API before asking for changes to it. If an edit goes wrong, ask it to undo the last edit.

## Configuration

Settings come from environment variables (most useful in a client's `env` block), or from a config file: `config.toml` in the user config folder, `open-kicad-mcp.toml` in the working directory, or a file passed with `--config`.

| Variable | Default | What it does |
|---|---|---|
| `OKM_MODE` | `write` | `readonly`, `manufacturing` (read plus exports) or `write`. Tools the mode doesn't allow are hidden. |
| `OKM_ALLOWED_ROOTS` | home and temp folders | Folders the tools may read and write, separated by the OS path separator. |
| `OKM_EAGER_TOOLSETS` | `1` | `0` lists only the starter kit (see above). |
| `OKM_BACKUPS`, `OKM_BACKUP_DIR` | on, per-user data folder | Backups taken before destructive writes. |
| `OKM_KICAD_CLI` | found automatically | Path to `kicad-cli`, if it is not in the usual place. |
| `OKM_ENABLE_JLCPCB`, `OKM_ENABLE_DIGIKEY`, … | off | Opt-in online providers. Each needs its own settings and credentials. |

The full list is in [docs/spec/02-behaviours.md](docs/spec/02-behaviours.md) §8.

**HTTP transport.** `open-kicad-mcp --transport http` serves Streamable HTTP on `127.0.0.1:8765`. Use `--http-address HOST:PORT` to change the address.

## Documentation

- [docs/development.md](docs/development.md): architecture, how tools are built, testing and the KiCad sandbox.
- [CONTRIBUTING.md](CONTRIBUTING.md): licensing rules for contributions, and continuous integration.
- [docs/DECISIONS.md](docs/DECISIONS.md) and [docs/decision-log.md](docs/decision-log.md): project decisions.
- [docs/spec/](docs/spec/): the functional specification of every tool.
- [docs/real-world-testing.md](docs/real-world-testing.md): tests against public KiCad designs.
- [docs/live-editing-evaluation.md](docs/live-editing-evaluation.md): what KiCad's IPC API allows while a document is open, and the options.

## Licence

Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE). KiCad is a trademark of the KiCad project, and this project is not affiliated with it.
