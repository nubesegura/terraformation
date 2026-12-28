"""Rebuilds the locking state from the versions of a lock object.

Events only *trigger* the process; the truth is the list of versions in storage:
a newer version means locked, a newer delete marker means released.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from terraformation_core.ingest import Ctx
from terraformation_core.models import LockInfo
from terraformation_core.names import StateRef
from terraformation_core.ports import VEntry
from terraformation_core.store import now_iso


def _ts(iso_s: str) -> datetime:
    return datetime.strptime(iso_s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def read_lock(ctx: Ctx, key: str, version_id: str) -> LockInfo:
    try:
        return LockInfo.model_validate(json.loads(ctx.reader.get(key, version_id)))
    except (ValueError, TypeError):
        ctx.logger.warning("unreadable lock file", key=key, version_id=version_id)
        return LockInfo(Who="desconocido")


def reconcile_lock(
    ctx: Ctx, ref: StateRef, key: str, entries: list[VEntry], *, event_time: str | None = None
) -> str:
    """``entries``: entries of the key (newest → oldest). Returns locked | released | none."""
    st = ctx.store
    asc = list(reversed(entries))
    history = {h["version_id"]: h for h in st.list_locks(ref)}
    last_item: dict[str, Any] | None = None

    for i, entry in enumerate(asc):
        if entry.is_delete_marker:
            continue
        released = asc[i + 1].last_modified if i + 1 < len(asc) else None
        item = history.get(entry.version_id)
        if item is None:
            info = read_lock(ctx, key, entry.version_id)
            item = {
                "version_id": entry.version_id,
                "acquired_s3": entry.last_modified,
                "acquired_at": info.created or entry.last_modified,
                "lock_id": info.id,
                "operation": info.operation,
                "who": info.who,
                "version": info.version,
                "path": info.path,
                "info": info.info,
                "released_at": None,
            }
            st.put_lock_history(ref, item)
        if released and item.get("released_at") != released:
            duration = int((_ts(released) - _ts(entry.last_modified)).total_seconds())
            st.update_lock_release(ref, item, released, max(duration, 0))
            item = {**item, "released_at": released, "duration_s": max(duration, 0)}
        last_item = item

    latest = next((e for e in entries if e.is_latest), entries[0] if entries else None)
    if latest is None:
        # No object is left: if there was an active lock, it was released (e.g. version deleted).
        prev = st.get_lock_current(ref)
        if not prev:
            return "none"
        released_at = event_time or now_iso()
        st.put_lock_current(ref, {**prev, "status": "RELEASED", "released_at": released_at})
        st.set_lock_summary(ref, None, "released")
        return "released"

    if latest.is_delete_marker:
        base = last_item or {}
        st.put_lock_current(ref, {**base, "status": "RELEASED", "released_at": latest.last_modified})
        st.set_lock_summary(ref, None, "released")
        return "released"

    assert last_item is not None
    current = {**last_item, "status": "LOCKED", "released_at": None}
    st.put_lock_current(ref, current)
    st.set_lock_summary(ref, current, "locked")
    return "locked"
