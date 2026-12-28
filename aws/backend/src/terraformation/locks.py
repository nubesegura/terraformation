"""Translates EventBridge notices of ``.tflock`` objects into lock reconciliation (D13)."""

from __future__ import annotations

from typing import Any

from terraformation.keys import parse_lock_key
from terraformation_core.ingest import Ctx
from terraformation_core.locks import reconcile_lock


def process_lock_event(ctx: Ctx, event: dict[str, Any]) -> str:
    detail = event.get("detail", {})
    key = detail.get("object", {}).get("key", "")
    ref = parse_lock_key(key)
    if ref is None:
        ctx.logger.info("ignored lock key", key=key)
        return "ignored"
    if detail.get("deletion-type") == "Permanently Deleted":
        ctx.logger.info("permanent delete (lifecycle or manual)", key=key, reason=detail.get("reason"))
    entries = ctx.reader.entries_for_key(key)
    return reconcile_lock(
        ctx,
        ref,
        key,
        entries,
        event_time=(event.get("time") or "")[:19] + "Z" if event.get("time") else None,
    )
