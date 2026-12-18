# SPDX-License-Identifier: Apache-2.0
from open_kicad_mcp.toolsets import discover


def test_discovery_imports_every_domain() -> None:
    # Every domain package must import cleanly and expose TOOLSETS (possibly empty).
    discover()
