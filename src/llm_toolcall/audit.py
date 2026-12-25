"""Audit records, kept apart from debugging traces."""

from __future__ import annotations

import json
import logging
import os
import threading
from typing import Any, Protocol

from .types import digest

Event = dict[str, Any]


class AuditSink(Protocol):
    def write(self, event: Event) -> None:
        """Persist one event, or raise. If this raises, the gateway does not run the tool."""


class LoggingAudit:
    """Default sink: one JSON line per event to the ``llm_toolcall.audit`` logger at INFO."""

    def __init__(self, logger: logging.Logger | None = None) -> None:
        self._log = logger or logging.getLogger("llm_toolcall.audit")

    def write(self, event: Event) -> None:
        self._log.info(json.dumps(event, sort_keys=True))


class MemoryAudit:
    """Keeps events in a list, for tests."""

    def __init__(self) -> None:
        self.events: list[Event] = []

    def write(self, event: Event) -> None:
        self.events.append(event)


class AuditTampered(Exception):
    """The hash chain does not verify."""


class JsonlAudit:
    """Append-only JSON lines, each chained to the one before by hash.

    Give a ``key`` held outside this host's reach, or anyone who can edit the file can rebuild the
    chain. Removing the newest lines is not detectable, so also ship events to separate storage.
    Use one file per process.
    """

    def __init__(self, path: str, *, key: bytes | None = None) -> None:
        self._key = key
        self._lock = threading.Lock()
        self._previous = ""
        if os.path.exists(path):
            _, self._previous = _walk(path, key)
        fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        self._file = os.fdopen(fd, "a", encoding="utf-8")

    def write(self, event: Event) -> None:
        with self._lock:
            record = {"event": event, "previous": self._previous}
            seal = digest(record, self._key)
            self._file.write(json.dumps({**record, "hash": seal}, sort_keys=True) + "\n")
            self._file.flush()
            os.fsync(self._file.fileno())
            self._previous = seal

    @property
    def keyed(self) -> bool:
        return self._key is not None

    def close(self) -> None:
        self._file.close()


def verify_audit(path: str, *, key: bytes | None = None) -> int:
    """Check a :class:`JsonlAudit` file. Returns the number of events, or raises AuditTampered."""
    return _walk(path, key)[0]


def _walk(path: str, key: bytes | None) -> tuple[int, str]:
    previous, count = "", 0
    with open(path, encoding="utf-8") as lines:
        for count, line in enumerate(lines, 1):
            try:
                row = json.loads(line)
                seal = digest({"event": row["event"], "previous": row["previous"]}, key)
                valid = row["previous"] == previous and row["hash"] == seal
            except (ValueError, KeyError, TypeError):
                valid = False
            if not valid:
                raise AuditTampered(f"{path}: line {count} does not verify")
            previous = seal
    return count, previous
