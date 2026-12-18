# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

from collections import Counter

from harness.runner.oracles import bom_rows, flatten, netlist_sets


def test_netlists_keep_pins_and_ignore_derived_names() -> None:
    text = """(export (nets (net (code 1) (name "{a}") (node (ref "R1") (pin "1")))
      (net (code 2) (name "{b}") (node (ref "R1") (pin "{pin}")))))"""
    one = netlist_sets(text.format(a="/VIN", b="Net-(R1-Pad2)", pin=2))
    two = netlist_sets(text.format(a="VIN", b="unconnected-(R1-Pad2)", pin=2))
    assert one == two
    assert one != netlist_sets(text.format(a="VIN", b="Net-(R1-Pad2)", pin=3))


def test_bom_rows_are_a_multiset() -> None:
    one, two = bom_rows('"R1","10k"\n"R2","1k"\n'), bom_rows("R2,1k\nR1,10k\n")
    assert one == two
    assert one != one + Counter({("R2", "1k"): 1})


def test_flatten_gives_dotted_leaf_paths() -> None:
    assert flatten({"a": [1, {"b": None}], "c": {}}) == {"a.0": 1, "a.1.b": None, "c": {}}
