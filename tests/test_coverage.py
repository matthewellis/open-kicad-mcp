# SPDX-License-Identifier: Apache-2.0
import importlib.util
from pathlib import Path


def test_every_feature_and_tool_is_accounted_for() -> None:
    path = Path(__file__).parent.parent / "scripts" / "check_coverage.py"
    spec = importlib.util.spec_from_file_location("check_coverage", path)
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    problems, _ = module.check()
    assert problems == []
