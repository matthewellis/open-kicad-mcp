# SPDX-License-Identifier: Apache-2.0
"""Shared error model (docs/spec/00-architecture.md section 7)."""

from __future__ import annotations

from enum import StrEnum
from typing import Any


class ErrorKind(StrEnum):
    INVALID_ARGUMENT = "invalid_argument"
    NOT_FOUND = "not_found"
    PATH_NOT_ALLOWED = "path_not_allowed"
    CONFLICT = "conflict"
    AMBIGUOUS_TARGET = "ambiguous_target"
    STALE_TARGET = "stale_target"
    PLAN_BLOCKED = "plan_blocked"
    KICAD_UNAVAILABLE = "kicad_unavailable"
    WRONG_DOCUMENT = "wrong_document"
    UNSAFE_FILE_FALLBACK = "unsafe_file_fallback"
    UNSUPPORTED_CAPABILITY = "unsupported_capability"
    EXTERNAL_TOOL_FAILED = "external_tool_failed"
    OUTCOME_UNCERTAIN = "outcome_uncertain"
    READBACK_MISMATCH = "readback_mismatch"
    CREDENTIALS_MISSING = "credentials_missing"
    NETWORK_ERROR = "network_error"
    INVALID_CONFIGURATION = "invalid_configuration"
    NOT_PERMITTED = "not_permitted"
    TOOLSET_NOT_LOADED = "toolset_not_loaded"
    UNKNOWN_TOOL = "unknown_tool"
    INTERNAL_ERROR = "internal_error"


class OkmError(Exception):
    """An expected failure, reported to the client as a structured tool error.

    ``fields`` holds the kind-specific fields, for example ``field``, ``path`` or ``paths``.
    """

    def __init__(
        self,
        kind: ErrorKind,
        message: str,
        *,
        reason: str | None = None,
        hint: str | None = None,
        **fields: Any,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.reason = reason
        self.hint = hint
        self.fields = fields

    def to_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {"kind": self.kind.value, "message": self.message}
        body.update({k: v for k, v in self.fields.items() if v is not None})
        if self.reason is not None:
            body["reason"] = self.reason
        if self.hint is not None:
            body["hint"] = self.hint
        return body
