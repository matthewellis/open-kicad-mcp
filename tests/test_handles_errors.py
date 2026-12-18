# SPDX-License-Identifier: Apache-2.0
from typing import Any

import pytest
from pydantic import ValidationError

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import decode_profile, encode_profile, file_revision, plan_revision
from open_kicad_mcp.server import _invalid_arguments  # pyright: ignore[reportPrivateUsage]
from open_kicad_mcp.toolsets import ToolInput


def test_profile_round_trip() -> None:
    handle = encode_profile(["project", "config", "project"])
    assert decode_profile(handle) == ("project", "config")
    assert decode_profile(encode_profile([])) == ()


@pytest.mark.parametrize("bad", ["", "garbage", "tp1.", "tp2.AAAA", "tp1.AAAAAAAA", "tp1.é"])
def test_malformed_profile(bad: str) -> None:
    with pytest.raises(OkmError) as exc:
        decode_profile(bad)
    assert exc.value.to_dict()["reason"] == "malformed_profile"


def test_revisions_change_with_content() -> None:
    assert file_revision(b"a") != file_revision(b"b")
    assert plan_revision("t", {}, {}, [1]) != plan_revision("t", {}, {}, [2])


def test_error_body_omits_missing_fields() -> None:
    error = OkmError(ErrorKind.NOT_FOUND, "No file.", what="file", name=None)
    assert error.to_dict() == {"kind": "not_found", "message": "No file.", "what": "file"}


def test_argument_errors_name_list_items_by_index() -> None:
    class Pad(ToolInput):
        height: float

    class Request(ToolInput):
        pads: list[Pad]

    arguments: dict[str, Any] = {"pads": [{}]}
    with pytest.raises(ValidationError) as caught:
        Request.model_validate(arguments)
    error = _invalid_arguments(caught.value, arguments)
    assert error.fields["field"] == "pads[0].height"
