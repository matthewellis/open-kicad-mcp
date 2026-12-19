# SPDX-License-Identifier: Apache-2.0
"""OKM_TEST_SHARD: CI splits the KiCad tests over jobs by test file."""

from __future__ import annotations

import pytest

from tests.conftest import shard_of, share


def test_shard_spec() -> None:
    assert shard_of(None) is None
    assert shard_of("2/3") == (2, 3)
    for bad in ("0/3", "4/3", "1", "a/b"):
        with pytest.raises(pytest.UsageError):
            shard_of(bad)


def test_every_file_lands_in_exactly_one_shard() -> None:
    sizes = {"a.py": 40, "b.py": 30, "c.py": 20, "d.py": 10, "e.py": 10, "f.py": 5}
    shards = share(sizes, 3)
    assert sorted(n for shard in shards for n in shard) == sorted(sizes)
    loads = sorted(sum(sizes[n] for n in shard) for shard in shards)
    assert loads == [35, 40, 40]
    assert share(sizes, 1) == [sorted(sizes, key=lambda n: (-sizes[n], n))]
