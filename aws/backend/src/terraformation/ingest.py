"""Translates EventBridge notices of state objects into ingestion calls."""

from __future__ import annotations

from typing import Any, cast

from aws_lambda_powertools import Logger

from terraformation.config import Settings
from terraformation.keys import parse_key, parse_lock_key
from terraformation.s3io import S3Reader
from terraformation.store import Store
from terraformation_core import ingest as core
from terraformation_core.ingest import (
    finalize_key,
    ingest_deleted,
    ingest_version,
    ingest_written,
    record_delete_marker,
)

logger = Logger(child=True)


class Ctx(core.Ctx):
    """Ingestion context of the AWS edition: DynamoDB store, S3 reader and Powertools logger."""

    def __init__(self, settings: Settings, store: Store, s3: S3Reader) -> None:
        super().__init__(settings, store, s3, logger, parse_key, parse_lock_key)

    @property
    def s3(self) -> S3Reader:
        return cast("S3Reader", self.reader)


def process_state_event(ctx: Ctx, event: dict[str, Any]) -> str:
    """Processes an EventBridge ``Object Created`` / ``Object Deleted`` event."""
    detail = event.get("detail", {})
    key = detail.get("object", {}).get("key", "")
    version_id = detail.get("object", {}).get("version-id") or ""
    ref = parse_key(key)
    if ref is None:
        logger.info("ignored key", key=key)
        return "ignored"
    kind = event.get("detail-type")
    if kind == "Object Created":
        return ingest_written(ctx, ref, key, version_id)
    if kind == "Object Deleted":
        purged = version_id if detail.get("deletion-type") == "Permanently Deleted" else ""
        return ingest_deleted(ctx, ref, key, purged)
    logger.warning("unexpected detail-type", detail_type=kind)
    return "ignored"


__all__ = ["Ctx", "finalize_key", "ingest_version", "process_state_event", "record_delete_marker"]
