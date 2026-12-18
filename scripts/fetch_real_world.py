# SPDX-License-Identifier: Apache-2.0
"""Download the real-world KiCad designs listed in harness/real_world/catalog.json.

These designs are third-party work under their own licences. They are fetched
into a folder outside the repository (default ``~/.local/share/okm-real-world``)
and are never committed or copied into fixtures: see docs/real-world-testing.md.

Only KiCad design files and licence/readme files are checked out, using a
shallow, blob-filtered sparse clone pinned to the commit recorded in the catalog.

    uv run python scripts/fetch_real_world.py                 # every entry
    uv run python scripts/fetch_real_world.py --tier A        # best entries only
    uv run python scripts/fetch_real_world.py --only-tier B   # one tier
    uv run python scripts/fetch_real_world.py --name skot/bitaxe
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

CATALOG = Path(__file__).resolve().parent.parent / "harness" / "real_world" / "catalog.json"
DEFAULT_DEST = Path.home() / ".local" / "share" / "okm-real-world"
SPARSE = [
    "*.kicad_pro",
    "*.kicad_sch",
    "*.kicad_pcb",
    "*.kicad_prl",
    "*.kicad_dru",
    "*.kicad_sym",
    "*.kicad_mod",
    "sym-lib-table",
    "fp-lib-table",
    "/LICENSE*",
    "/LICENCE*",
    "/COPYING*",
    "/README*",
]


def git(*args: str, cwd: Path | None = None) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, stdout=subprocess.DEVNULL)


def fetch(entry: dict[str, object], dest: Path) -> None:
    name = str(entry["name"])
    commit = str(entry["commit"])
    target = dest / name.replace("/", "__")
    if (target / ".git").exists():
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=target, capture_output=True, text=True, check=False
        ).stdout.strip()
        if head == commit:
            print(f"ok      {name}")
            return
    else:
        target.mkdir(parents=True, exist_ok=True)
        git("init", "-q", cwd=target)
        git("remote", "add", "origin", f"https://github.com/{name}.git", cwd=target)
        git("config", "core.sparseCheckout", "true", cwd=target)
        git("sparse-checkout", "set", "--no-cone", *SPARSE, cwd=target)
    git("fetch", "-q", "--depth", "1", "--filter=blob:none", "origin", commit, cwd=target)
    git("checkout", "-q", "--detach", "FETCH_HEAD", cwd=target)
    print(f"fetched {name} @ {commit[:10]}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Download the real-world KiCad designs.")
    ap.add_argument("--dest", type=Path, default=DEFAULT_DEST)
    ap.add_argument("--tier", choices=["A", "B", "C"], help="fetch this tier and better")
    ap.add_argument("--only-tier", choices=["A", "B", "C"], help="fetch exactly this tier")
    ap.add_argument("--name", action="append", help="fetch only these owner/repo names")
    args = ap.parse_args()
    entries = json.loads(CATALOG.read_text())["designs"]
    if args.tier:
        entries = [e for e in entries if e["tier"] <= args.tier]
    if args.only_tier:
        entries = [e for e in entries if e["tier"] == args.only_tier]
    if args.name:
        entries = [e for e in entries if e["name"] in args.name]
    args.dest.mkdir(parents=True, exist_ok=True)
    failed = []
    for e in entries:
        try:
            fetch(e, args.dest)
        except subprocess.CalledProcessError as exc:
            failed.append(e["name"])
            print(f"FAILED  {e['name']}: {exc}", file=sys.stderr)
    print(f"{len(entries) - len(failed)}/{len(entries)} designs in {args.dest}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
