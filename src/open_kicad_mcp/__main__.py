# SPDX-License-Identifier: Apache-2.0
"""Command line: ``okm [serve|doctor|transaction|version]``; by default it serves on stdio."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

import anyio

from . import __version__
from .errors import OkmError
from .kicad import safety
from .server import ToolContext, build_server
from .settings import Settings, StartupError, load_settings
from .tools.meta.info import ServerInfoInput, get_server_info


def transaction(argv: list[str], settings: Settings) -> int:
    """Inspect or finish multi-file writes that a crash interrupted."""
    parser = argparse.ArgumentParser(prog="okm transaction")
    parser.add_argument("action", choices=["status", "recover", "abandon"])
    parser.add_argument("project_dir", type=Path)
    parser.add_argument("id", nargs="?", help="transaction id; required by abandon")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    if args.action == "abandon" and not args.id:
        parser.error("abandon needs a transaction id")
    roots = settings.allowed_roots
    try:
        if args.action == "abandon":
            aside = safety.abandon_transaction(args.project_dir, args.id, force=args.force)
            print(json.dumps({"abandoned": str(aside)}, indent=2))
            return 0
        if args.action == "recover":
            found = safety.recover_transactions(
                args.project_dir,
                lock_dir=settings.lock_dir,
                transaction_id=args.id,
                backup=settings.backup_policy,
                allowed_roots=roots,
            )
        else:
            found = safety.transaction_status(args.project_dir, allowed_roots=roots)
    except OkmError as exc:
        print(json.dumps({"error": exc.to_dict()}, indent=2), file=sys.stderr)
        return 1
    report = [
        {
            "id": status.id,
            "created": status.created,
            "label": status.label,
            "targets": [{"path": str(t.path), "state": t.state} for t in status.targets],
        }
        for status in found
    ]
    print(json.dumps(report, indent=2))
    return 0


async def doctor(settings: Settings) -> dict[str, Any]:
    """What ``get_server_info`` reports, without serving."""
    ctx = ToolContext(build_server(settings), "cli", (), "default", False)
    info = await get_server_info(ServerInfoInput(), ctx)
    return {**info.model_dump(mode="json"), "warnings": [asdict(w) for w in ctx.warnings]}


def print_report(report: dict[str, Any]) -> None:
    for name in ("kicad_cli", "kicad_gui"):
        program = report[name]
        version = f" {program['version']}" if program.get("version") else ""
        print(f"{name}: {program['probe_status']}{version} {program['path'] or ''}".rstrip())
    ipc = report["ipc"]
    problem = ipc["ipc_failure"]["message"] if ipc["ipc_failure"] else "no answer in time"
    print(f"ipc: {'reachable' if ipc['reachable'] else problem} {ipc['endpoint'] or ''}".rstrip())
    print(f"config: {report['configuration']['selected_path'] or 'defaults'}")
    print(f"mode: {report['mode']}")
    for name, feature in (report["capabilities"] or {}).get("features", {}).items():
        reason = f" ({feature['reason']})" if feature.get("reason") else ""
        print(f"  {'yes' if feature['available'] else 'no ':3} {name}{reason}")
    for warning in report["warnings"]:
        print(f"warning: {warning['message']}")


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["transaction"]:
        try:
            sys.exit(transaction(argv[1:], load_settings()))
        except StartupError as exc:
            sys.exit(f"okm: {exc}")
    parser = argparse.ArgumentParser(prog="okm", description="MCP server for KiCad.")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument(
        "command", nargs="?", choices=["serve", "doctor", "version"], default="serve"
    )
    parser.add_argument("--transport", choices=["stdio", "http", "both"])
    parser.add_argument("--http-address", metavar="HOST:PORT")
    parser.add_argument("--config", metavar="PATH")
    parser.add_argument("--json", action="store_true", help="doctor: print the full report")
    args = parser.parse_args(argv)
    if args.command == "version":
        print(__version__)
        return
    try:
        settings = load_settings(
            {
                "transport": args.transport,
                "http_address": args.http_address,
                "config": args.config,
            }
        )
        # stdout carries protocol messages only, so logs always go to stderr.
        logging.basicConfig(
            stream=sys.stderr,
            level=settings.log_level.upper(),
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )
        for warning in settings.warnings:
            logging.getLogger("open_kicad_mcp").warning("configuration: %s", warning)
        if args.command == "doctor":
            report = anyio.run(doctor, settings)
            print(json.dumps(report, indent=2)) if args.json else print_report(report)
            return
        server = build_server(settings)
    except StartupError as exc:
        sys.exit(f"okm: {exc}")
    try:
        anyio.run(server.run)
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
