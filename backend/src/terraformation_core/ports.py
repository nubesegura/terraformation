"""What each cloud provides to read states and to log."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class VEntry:
    """One version (or delete mark) of a stored object.

    ``last_modified`` is UTC as ``YYYY-MM-DDTHH:MM:SSZ``; other formats are not accepted.
    """

    key: str
    version_id: str
    last_modified: str
    is_latest: bool
    is_delete_marker: bool
    size: int = 0


class Reader(Protocol):
    def head(self, key: str, version_id: str) -> tuple[str, int] | None:
        """(last modified, formatted as in ``VEntry``; size) or ``None`` if the version no longer exists."""

    def get(self, key: str, version_id: str) -> bytes:
        """Content of one exact version."""

    def list_entries(self, *, start_after_key: str = "") -> Iterator[VEntry]:
        """Entries ordered by key and, within a key, newest to oldest."""

    def entries_for_key(self, key: str) -> list[VEntry]:
        """Entries (newest to oldest) of an exact key."""


class Log(Protocol):
    """Structured logger supplied by the edition."""

    def info(self, msg: str, /, *args: Any, **fields: Any) -> None: ...

    def warning(self, msg: str, /, *args: Any, **fields: Any) -> None: ...
