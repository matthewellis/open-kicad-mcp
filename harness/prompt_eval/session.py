# SPDX-License-Identifier: Apache-2.0
"""One headless Claude Code session that builds a design through an isolated open-kicad-mcp.

Claude itself gets no built-in tools (no shell, no file access), no skills, plugins, hooks or user
settings, and exactly one MCP server: open-kicad-mcp under the harness's OS sandbox, which can
write only inside the case folder and can reach no KiCad. The session's own ``init`` event is
checked against that, and the session is stopped if it shows anything else.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from harness.runner.drivers import okm_config
from harness.runner.isolation import isolate, offline_endpoint

from .trace import Live

SERVER = "okm"
TOOL_PREFIX = f"mcp__{SERVER}__"
#: Built-in tools that only reach this session's MCP servers, so they may stay.
MCP_HELPERS = frozenset({"ToolSearch", "ListMcpResourcesTool", "ReadMcpResourceTool"})
#: What Claude Code itself needs from the caller's environment; everything else is dropped.
_CLAUDE_ENV = ("HOME", "USER", "LOGNAME", "PATH", "LANG", "LC_ALL", "TERM", "SHELL", "TMPDIR")
MAX_ERROR_TEXTS = 60
ERROR_TEXT_CHARS = 500
SKILLS = Path(__file__).resolve().parents[2] / "plugin" / "skills"

INSTRUCTIONS = """\
You are working headless: nobody will answer questions, so make reasonable engineering choices \
yourself and say what they were at the end.

Build the design described in the user's message as a KiCad 10 project in the folder {work}, \
using only the open-kicad-mcp tools. The folder is empty and is the only place you can write.

The finished design needs:
- a schematic with every part, its value and footprint, that passes ERC;
- a board with an outline, every footprint placed, every net routed, that passes DRC and \
matches the schematic;
- fabrication outputs (Gerbers, drill files, BOM and component positions) in {work}/fab.

End with a short summary: what you built, the choices you made, and anything left unfinished.
"""

NARRATE = """
Narrate as you work, for the people who will review this session: before each tool call or \
group of calls, write one or two plain sentences on what you are about to do and why. When a \
result surprises you or a call fails, say what you make of it and what you will do next.
"""


def instructions(work: Path, *, skills: bool = True, narrate: bool = True) -> str:
    """The system prompt appended to Claude Code's own for the building session."""
    text = INSTRUCTIONS.format(work=work) + (NARRATE if narrate else "")
    return text + ("\n\nGuidance for this server:\n\n" + skills_text() if skills else "")


class IsolationBroken(RuntimeError):
    """The session offered Claude something beyond the isolated server."""


@dataclass
class Transcript:
    """What the session did, reduced from Claude Code's stream-json output."""

    init: dict[str, Any] = field(default_factory=dict)
    tool_calls: Counter[str] = field(default_factory=Counter)
    tool_errors: Counter[str] = field(default_factory=Counter)
    calls_in_order: list[str] = field(default_factory=list)
    error_texts: list[dict[str, str]] = field(default_factory=list)
    result: dict[str, Any] = field(default_factory=dict)
    stopped: str | None = None
    _pending: dict[str, str] = field(default_factory=dict)

    def feed(self, event: Mapping[str, Any]) -> None:
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            self.init = dict(event)
        elif kind == "assistant":
            for block in _content(event):
                if block.get("type") == "tool_use":
                    name = str(block.get("name", ""))
                    self.tool_calls[name] += 1
                    self.calls_in_order.append(name)
                    self._pending[str(block.get("id", ""))] = name
        elif kind == "user":
            for block in _content(event):
                if block.get("type") == "tool_result" and block.get("is_error"):
                    name = self._pending.get(str(block.get("tool_use_id", "")), "?")
                    self.tool_errors[name] += 1
                    if len(self.error_texts) < MAX_ERROR_TEXTS:
                        text = _result_text(block.get("content"))[:ERROR_TEXT_CHARS]
                        self.error_texts.append({"tool": name.removeprefix(TOOL_PREFIX),
                                                 "text": text})  # fmt: skip
        elif kind == "result":
            self.result = dict(event)

    def summary(self) -> dict[str, Any]:
        usage = self.result.get("usage") or {}
        return {
            "model": self.init.get("model"),
            "stopped": self.stopped,
            "result_subtype": self.result.get("subtype"),
            "is_error": self.result.get("is_error"),
            "turns": self.result.get("num_turns"),
            "duration_s": round((self.result.get("duration_ms") or 0) / 1000, 1),
            "cost_usd": self.result.get("total_cost_usd"),
            "tokens": {
                key: usage.get(key)
                for key in (
                    "input_tokens",
                    "output_tokens",
                    "cache_read_input_tokens",
                    "cache_creation_input_tokens",
                )
                if key in usage
            },
            "tool_calls": sum(self.tool_calls.values()),
            "distinct_tools": len(self.tool_calls),
            "tool_errors": sum(self.tool_errors.values()),
            "calls_by_tool": dict(self.tool_calls.most_common()),
            "errors_by_tool": dict(self.tool_errors.most_common()),
            "final_message": self.result.get("result"),
            "error_texts": self.error_texts,
        }


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(b.get("text", "")) for b in content if isinstance(b, Mapping))
    return ""


def _content(event: Mapping[str, Any]) -> Iterable[Mapping[str, Any]]:
    content = (event.get("message") or {}).get("content")
    return [b for b in content if isinstance(b, Mapping)] if isinstance(content, list) else []


def check_init(
    init: Mapping[str, Any],
    *,
    tools: frozenset[str] = MCP_HELPERS,
    servers: frozenset[str] = frozenset({SERVER}),
) -> list[str]:
    """Everything in the session's ``init`` event that the isolation does not allow.

    Allowed: the tools of ``servers``, the built-in ``tools``, nothing else.
    """
    problems = []
    for tool in init.get("tools") or []:
        own = any(str(tool).startswith(f"mcp__{name}__") for name in servers)
        if not (own or tool in tools):
            problems.append(f"tool {tool}")
    for server in init.get("mcp_servers") or []:
        name = server.get("name") if isinstance(server, Mapping) else server
        if name not in servers:
            problems.append(f"MCP server {name}")
        elif isinstance(server, Mapping) and server.get("status") not in (None, "connected"):
            problems.append(f"MCP server {name} is {server.get('status')}")
    problems += [f"skill {item}" for item in init.get("skills") or []]
    problems += [f"slash command {item}" for item in init.get("slash_commands") or []]
    # Claude Code's own built-in plugins add no tools here (any tool would be caught above).
    for plugin in init.get("plugins") or []:
        if not (isinstance(plugin, Mapping) and plugin.get("path") == "builtin"):
            problems.append(f"plugin {plugin}")
    # Agents can only be reached through the Agent tool, which the tool check already refuses.
    return problems


def skills_text(folder: Path = SKILLS) -> str:
    """The plugin's skills, given whole in the system prompt (Claude Code's own skill loading
    would also offer the user's installed skills)."""
    parts = []
    for skill in sorted(folder.glob("*/SKILL.md")):
        parts.append(f"<skill name={skill.parent.name!r}>\n{skill.read_text('utf-8')}\n</skill>")
    return "\n\n".join(parts)


@dataclass(frozen=True)
class SessionOptions:
    claude: str
    model: str | None = None
    timeout_s: float = 45 * 60
    skills: bool = True
    eager_toolsets: bool | None = None
    freerouting_jar: Path | None = None
    java: Path | None = None
    narrate: bool = True
    live: bool = True


def mcp_config(root: Path, work: Path, options: SessionOptions) -> dict[str, Any]:
    """The only MCP server the session gets: open-kicad-mcp, wrapped by the harness sandbox."""
    config = okm_config()
    endpoint = offline_endpoint(root)
    env = {
        "KICAD_API_SOCKET": endpoint,
        "OKM_IPC_ENDPOINT": endpoint,
        "OKM_SANDBOX_SOCKETS": endpoint.removeprefix("ipc://"),
        "OKM_TEST_SANDBOX": "1",
        "OKM_ALLOWED_ROOTS": str(work),
        "OKM_MODE": "write",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    readable = list(config.readable)
    if options.eager_toolsets is not None:
        env["OKM_EAGER_TOOLSETS"] = "1" if options.eager_toolsets else "0"
    if options.freerouting_jar is not None:
        # The sandbox hides the user's home, so the router is copied into the case folder.
        jar = root / "tools" / options.freerouting_jar.name
        jar.parent.mkdir(exist_ok=True)
        shutil.copy2(options.freerouting_jar, jar)
        env["OKM_FREEROUTING_JAR"] = str(jar)
    if options.java is not None:
        java = options.java.resolve()
        env["OKM_JAVA"] = str(java)
        readable.append(java.parent.parent)
    wrapped = isolate(root, config.command, config.args, env=env, readable=readable)
    return {
        "mcpServers": {
            SERVER: {"type": "stdio", "command": wrapped.command, "args": wrapped.args,
                     "env": wrapped.env}
        }
    }  # fmt: skip


def claude_command(brief: str, config_path: Path, work: Path, options: SessionOptions) -> list[str]:
    system = instructions(work, skills=options.skills, narrate=options.narrate)
    command = [
        options.claude,
        "--print",
        "--output-format", "stream-json",
        "--verbose",
        "--tools", "",
        "--strict-mcp-config",
        "--mcp-config", str(config_path),
        "--allowedTools", f"mcp__{SERVER}",
        "--permission-prompts", "none",
        "--setting-sources", "project",
        "--disable-slash-commands",
        "--no-session-persistence",
        "--append-system-prompt", system,
    ]  # fmt: skip
    if options.model:
        command += ["--model", options.model]
    return [*command, brief]


def claude_env(source: Mapping[str, str] = os.environ) -> dict[str, str]:
    return {name: source[name] for name in _CLAUDE_ENV if name in source}


def run_session(
    brief: str,
    root: Path,
    work: Path,
    transcript_path: Path,
    options: SessionOptions,
) -> Transcript:
    """Run Claude Code on ``brief`` and keep every event in ``transcript_path``."""
    config_path = root / "mcp.json"
    config_path.write_text(json.dumps(mcp_config(root, work, options), indent=2), "utf-8")
    command = claude_command(brief, config_path, work, options)
    live = Live(options.live)
    return run_claude(command, work, transcript_path, options.timeout_s, check_init, live)


def run_claude(
    command: Sequence[str],
    cwd: Path,
    transcript_path: Path,
    timeout_s: float,
    check: Callable[[Mapping[str, Any]], list[str]],
    live: Live | None = None,
) -> Transcript:
    """Run one headless Claude Code process; stop it if ``check`` finds a problem at start."""
    transcript = Transcript()
    stderr_path = transcript_path.with_suffix(".stderr.txt")
    with stderr_path.open("w", encoding="utf-8") as stderr:
        process = subprocess.Popen(
            list(command),
            cwd=cwd,
            env=claude_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=stderr,
            text=True,
            start_new_session=True,
        )
        timer = threading.Timer(timeout_s, _stop, (process, transcript, "timeout"))
        timer.start()
        started = time.monotonic()
        try:
            assert process.stdout is not None
            with transcript_path.open("w", encoding="utf-8") as log:
                for line in process.stdout:
                    log.write(line)
                    log.flush()
                    with contextlib.suppress(json.JSONDecodeError):
                        event = json.loads(line)
                        transcript.feed(event)
                        if event.get("type") == "system" and event.get("subtype") == "init":
                            if problems := check(event):
                                _stop(process, transcript, "isolation")
                                raise IsolationBroken("; ".join(problems))
                            _progress(f"session started ({event.get('model')})")
                        elif live is not None and live.enabled:
                            live.feed(event)
                        elif event.get("type") == "assistant" and transcript.calls_in_order:
                            _progress_calls(transcript, started)
            process.wait()
        finally:
            timer.cancel()
            if process.poll() is None:
                _stop(process, transcript, transcript.stopped or "harness")
    if stderr_path.stat().st_size == 0:
        stderr_path.unlink()
    return transcript


_last_report = [0.0]


def _progress(text: str) -> None:
    print(f"    {text}", file=sys.stderr, flush=True)  # noqa: T201


def _progress_calls(transcript: Transcript, started: float) -> None:
    now = time.monotonic()
    if now - _last_report[0] >= 60:
        _last_report[0] = now
        last = transcript.calls_in_order[-1].removeprefix(TOOL_PREFIX)
        count = len(transcript.calls_in_order)
        _progress(f"{(now - started) / 60:.0f} min, {count} tool calls (last: {last})")


def _stop(process: subprocess.Popen[str], transcript: Transcript, reason: str) -> None:
    """Stop the session and everything it started (its own process group only)."""
    transcript.stopped = transcript.stopped or reason
    if process.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)


def find_claude(explicit: str | None = None) -> str | None:
    if explicit:
        return explicit
    found = shutil.which("claude")
    fallback = Path.home() / ".local" / "bin" / "claude"
    return found or (str(fallback) if fallback.exists() else None)


def find_freerouting(explicit: Path | None = None) -> Path | None:
    if explicit:
        return explicit
    folder = Path.home() / ".local" / "share" / "freerouting"
    jars = sorted(folder.glob("freerouting-*.jar"), key=_jar_version) if folder.is_dir() else []
    return jars[-1] if jars else None


def _jar_version(path: Path) -> tuple[int, ...]:
    digits = path.stem.removeprefix("freerouting-").split(".")
    return tuple(int(d) for d in digits if d.isdigit())


def find_java(explicit: Path | None = None) -> Path | None:
    if explicit:
        return explicit
    for candidate in ("/opt/homebrew/opt/openjdk/bin/java", "/usr/lib/jvm/default-java/bin/java"):
        if Path(candidate).exists():
            return Path(candidate)
    return None
