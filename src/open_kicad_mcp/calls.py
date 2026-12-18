# SPDX-License-Identifier: Apache-2.0
"""Call records: a ring buffer, counters and an optional JSONL log (A-META-03).

Arguments and results are never stored, only their sizes.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)
BUFFER_SIZE = 100


@dataclass(frozen=True)
class CallRecord:
    call_id: str
    ts_ms: int
    tool: str
    toolset: str | None
    duration_ms: float
    status: str
    args_bytes: int
    result_bytes: int
    transport: str
    error_kind: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if k != "error_kind" or v is not None}


@dataclass
class ToolCounters:
    total: int = 0
    errors: int = 0
    not_found: int = 0
    partial: int = 0
    uncertain: int = 0
    total_duration_ms: float = 0
    max_duration_ms: float = 0
    last_status: str = ""
    last_ts_ms: int = 0


@dataclass
class CallLog:
    path: Path | None = None
    started_at_ms: int = field(default_factory=lambda: int(time.time() * 1000))
    records: deque[CallRecord] = field(
        default_factory=lambda: deque[CallRecord](maxlen=BUFFER_SIZE)
    )
    per_tool: dict[str, ToolCounters] = field(default_factory=dict[str, ToolCounters])
    total: int = 0
    write_errors: int = 0
    _nonce: str = field(default_factory=lambda: secrets.token_hex(4))

    def record(self, **values: Any) -> CallRecord:
        self.total += 1
        record = CallRecord(call_id=f"{self._nonce}{self.total:08x}", **values)
        self.records.append(record)
        # Names of tools that do not exist come from the client, so they share one counter.
        key = "(unknown)" if record.error_kind == "unknown_tool" else record.tool
        counters = self.per_tool.setdefault(key, ToolCounters())
        counters.total += 1
        counters.errors += record.status in {"error", "uncertain"}
        counters.not_found += record.status == "not_found"
        counters.partial += record.status == "partial"
        counters.uncertain += record.status == "uncertain"
        counters.total_duration_ms += record.duration_ms
        counters.max_duration_ms = max(counters.max_duration_ms, record.duration_ms)
        counters.last_status, counters.last_ts_ms = record.status, record.ts_ms
        self._append(record)
        return record

    def _append(self, record: CallRecord) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as stream:
                stream.write(json.dumps(record.to_dict()) + "\n")
        except OSError as exc:
            self.write_errors += 1
            logger.warning("cannot append to the call log: %s", exc)
