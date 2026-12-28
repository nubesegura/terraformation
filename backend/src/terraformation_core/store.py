"""What is stored and when. Each edition implements it on its own database."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any, Protocol

from terraformation_core.models import Instance, StateSummary
from terraformation_core.names import StateRef


def sort_value(last_modified: str, serial: int, version_id: str) -> str:
    """Total order of versions: last modification, serial, version id."""
    return f"{last_modified}#{serial:012d}#{version_id}"


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


Cursor = dict[str, Any]


class Store(Protocol):
    """Returned values are plain Python types. Dates are UTC as ``YYYY-MM-DDTHH:MM:SSZ``.

    Keys read by the core:

    * summary: project, workspace, path, last_modified, serial, lineage, terraform_version,
      resource_count, version_count, current_version_id, deleted, by_type, by_provider, by_module,
      lock_state, lock_who, lock_operation, lock_id, lock_created.
    * version: kind (state | delete_marker), sort, version_id, last_modified, key, bucket, size, serial,
      lineage, terraform_version, resource_count, added, removed, modified, parse_error.
    * lock: version_id, acquired_s3 (date of the lock object), acquired_at, released_at, duration_s,
      lock_id, operation, who, version, path, info; the current one also has status.
    * resource: project, workspace, path, address, type, name, module, provider, mode, index, attrs.
    """

    def clone(self) -> Store:
        """An equivalent store that another thread may use."""

    # ---- summary -------------------------------------------------------------------------
    def get_summary(self, ref: StateRef) -> dict[str, Any] | None: ...

    def promote_summary(
        self,
        ref: StateRef,
        *,
        sort: str,
        version_id: str,
        last_modified: str,
        serial: int,
        lineage: str,
        terraform_version: str,
        summary: StateSummary,
        outputs: int,
    ) -> bool:
        """Marks the version as current if it is newer. ``False`` if it arrived out of order."""

    def mark_deleted(self, ref: StateRef, deleted_at: str) -> None: ...

    def set_lock_summary(self, ref: StateRef, lock: dict[str, Any] | None, state: str) -> None:
        """Reflects the lock in the summary (``state``: locked | released)."""

    # ---- versions ------------------------------------------------------------------------
    def list_versions(self, ref: StateRef) -> list[dict[str, Any]]:
        """All history entries ordered oldest to newest."""

    def version_exists(self, ref: StateRef, last_modified: str, version_id: str) -> bool: ...

    def put_version(self, ref: StateRef, item: dict[str, Any]) -> bool:
        """Saves a version once and counts it. ``False`` if it already existed."""

    def update_changes(
        self, ref: StateRef, version: dict[str, Any], added: int, removed: int, modified: int
    ) -> None: ...

    def delete_version(self, ref: StateRef, version: dict[str, Any]) -> None: ...

    # ---- resources -----------------------------------------------------------------------
    def sync_resources(self, ref: StateRef, instances: list[Instance], sort: str) -> tuple[int, int]:
        """Leaves the stored resources equal to ``instances``. Returns (written, deleted)."""

    def clear_resources(self, ref: StateRef) -> int: ...

    # ---- locks ---------------------------------------------------------------------------
    def list_locks(self, ref: StateRef) -> list[dict[str, Any]]:
        """Lock history ordered oldest to newest."""

    def put_lock_history(self, ref: StateRef, item: dict[str, Any]) -> bool:
        """Saves a lock once and counts it. ``False`` if it already existed."""

    def update_lock_release(
        self, ref: StateRef, lock: dict[str, Any], released_at: str, duration_s: int
    ) -> None: ...

    def get_lock_current(self, ref: StateRef) -> dict[str, Any] | None: ...

    def put_lock_current(self, ref: StateRef, item: dict[str, Any]) -> None: ...

    # ---- lineage -------------------------------------------------------------------------
    def link_lineage(self, ref: StateRef, lineage: str) -> None: ...

    # ---- reads of the API ----------------------------------------------------------------
    def summaries(self) -> list[dict[str, Any]]:
        """All summaries, newest first."""

    def locked_summaries(self) -> list[dict[str, Any]]: ...

    def get_version(self, ref: StateRef, last_modified: str, version_id: str) -> dict[str, Any] | None: ...

    def list_resources(self, ref: StateRef) -> list[dict[str, Any]]:
        """Resources of the current version, as stored."""

    def state_activity(self, ref: StateRef, first_day: str, last_day: str) -> dict[str, int]:
        """Versions of one state per day (``YYYY-MM-DD``), both days included."""

    def activity(self, first_day: str, last_day: str) -> dict[str, dict[str, Any]]:
        """Per day (``YYYY-MM-DD``): ``versions`` and ``locks`` of every state."""

    def search_pages(
        self,
        *,
        type: str | None,
        name: str | None,
        project: str | None,
        workspace: str | None,
        path: str | None,
        start: Cursor | None,
    ) -> Iterator[tuple[list[dict[str, Any]], Cursor | None]]:
        """Pages of candidate resources, each with the cursor that follows it.

        Candidates may include resources that do not match; the caller filters them.
        """
