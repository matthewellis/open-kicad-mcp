# SPDX-License-Identifier: Apache-2.0
"""Arguments that several of the editing tools take."""

from __future__ import annotations

from typing import Annotated

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError

Millimetres = Annotated[float, Field(allow_inf_nan=False, ge=-100_000, le=100_000)]
Reference = Annotated[
    str, Field(min_length=1, description="The designator as stored, such as R1 or R?.")
]
References = Annotated[list[str], Field(min_length=1, description="Several designators.")]
UnitNumber = Annotated[int, Field(ge=1)]


def one_or_many(reference: str | None, references: list[str] | None) -> list[str]:
    """The designators of a call that takes either form, without repeats."""
    if (reference is None) == (references is None):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Give either reference or references.",
            field="reference",
            reason="exactly_one_of",
            fields=["reference", "references"],
        )
    return [reference] if reference is not None else list(dict.fromkeys(references or ()))
