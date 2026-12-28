"""API dependencies: data access, cache of parsed states, utilities."""

from __future__ import annotations

import base64
import json
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import UTC, datetime
from typing import Any, TypeVar

from aws_lambda_powertools import Logger
from boto3.dynamodb.conditions import Key
from fastapi import HTTPException

from terraformation.api.schemas import LockOut
from terraformation.config import Settings
from terraformation.keys import DEFAULT_PATH, StateRef
from terraformation.s3io import S3Reader
from terraformation.store import Store, plain
from terraformation_core.models import ParsedState
from terraformation_core.parser import StateParseError, parse_state

logger = Logger(service="api")

T = TypeVar("T")

MAX_WORKERS = 8
TIME_BUDGET_S = 20.0  # below the 29 s API limit; covers listing, reading and building
BUILD_RESERVE_S = 3.0  # kept free for building the response after the reads


def encode_cursor(key: dict[str, Any] | None) -> str | None:
    if not key:
        return None
    return base64.urlsafe_b64encode(json.dumps(key).encode()).decode()


def decode_cursor(cursor: str | None) -> dict[str, Any] | None:
    if not cursor:
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor.encode()))
    except ValueError as exc:
        raise HTTPException(400, "invalid cursor") from exc
    if not isinstance(data, dict):
        raise HTTPException(400, "invalid cursor")
    return data


def parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


class Services:
    """Bundles configuration, DynamoDB and S3 (replaceable in tests)."""

    def __init__(self, settings: Settings, store: Store, s3: S3Reader, bedrock: Any = None) -> None:
        self.settings = settings
        self.store = store
        self.s3 = s3
        self.bedrock = bedrock
        self._cache: OrderedDict[tuple[str, str], ParsedState] = OrderedDict()

    # ---- tiempo -----------------------------------------------------------------------------
    def now(self) -> datetime:
        return datetime.now(UTC)

    # ---- locks ------------------------------------------------------------------------------
    def lock_out(self, summary: dict[str, Any] | None, current: dict[str, Any] | None = None) -> LockOut:
        state = (summary or {}).get("lock_state")
        if state == "locked":
            s = summary or {}
            since = s.get("lock_created") or (current or {}).get("acquired_at")
            started = parse_ts(since)
            elapsed = int((self.now() - started).total_seconds()) if started else None
            threshold = self.settings.lock_alert_minutes * 60
            return LockOut(
                status="locked",
                who=s.get("lock_who", ""),
                operation=s.get("lock_operation", ""),
                lock_id=s.get("lock_id", ""),
                since=since,
                duration_s=elapsed,
                alert=elapsed is not None and elapsed > threshold,
            )
        if state == "released":
            c = current or {}
            return LockOut(
                status="released",
                who=c.get("who", ""),
                operation=c.get("operation", ""),
                lock_id=c.get("lock_id", ""),
                since=c.get("acquired_at"),
                released_at=c.get("released_at"),
            )
        return LockOut(status="none_detected")

    # ---- lecturas ---------------------------------------------------------------------------
    def summary(self, ref: StateRef) -> dict[str, Any]:
        item = self.store.get_summary(ref)
        if not item:
            raise HTTPException(404, f"proyecto no encontrado: {ref.project} ({ref.workspace})")
        return plain(item)  # type: ignore[no-any-return]

    def version_item(self, ref: StateRef, version_id: str) -> dict[str, Any]:
        if version_id in {"current", "latest"}:
            version_id = str(self.summary(ref).get("current_version_id", ""))
        for item in self.store.list_versions(ref):
            if item["version_id"] == version_id:
                return plain(item)  # type: ignore[no-any-return]
        raise HTTPException(404, f"version not found: {version_id}")

    def load_state(self, item: dict[str, Any]) -> ParsedState:
        """Downloads and parses a version from S3 (LRU of 4 states per container)."""
        if item.get("kind") != "state" or item.get("parse_error"):
            raise HTTPException(
                422,
                f"the version does not contain a readable state: {item.get('parse_error', item.get('kind'))}",
            )
        ck = (item["key"], item["version_id"])
        if ck in self._cache:
            self._cache.move_to_end(ck)
            return self._cache[ck]
        parsed = self.read_state(item)
        self._cache[ck] = parsed
        while len(self._cache) > 4:
            self._cache.popitem(last=False)
        return parsed

    def read_state(self, item: dict[str, Any]) -> ParsedState:
        """Downloads and parses a version without touching the shared cache."""
        if item.get("kind") != "state" or item.get("parse_error"):
            raise HTTPException(422, "the version does not contain a readable state")
        try:
            return parse_state(self.s3.get(item["key"], item["version_id"]))
        except StateParseError as exc:
            raise HTTPException(422, str(exc)) from exc

    def project_states(self, project: str, workspace: str) -> list[dict[str, Any]]:
        """Summaries of the current (not deleted) states of a project and workspace, newest first."""
        return [
            s
            for s in self.summaries()
            if s.get("project") == project and s.get("workspace") == workspace and not s.get("deleted")
        ]

    def fetch_parallel(
        self, paths: list[str], fn: Callable[[Store, str], T], deadline: float | None = None
    ) -> tuple[dict[str, T], dict[str, str]]:
        """Runs ``fn(store, path)`` per state path until ``deadline`` (monotonic); failures are skipped.

        Each worker thread gets its own store (boto3 resources are not thread-safe).
        """
        if deadline is None:
            deadline = time.monotonic() + TIME_BUDGET_S - BUILD_RESERVE_S
        pool = ThreadPoolExecutor(max_workers=MAX_WORKERS)
        local = threading.local()

        def run(path: str) -> T:
            if not hasattr(local, "store"):
                local.store = self.store.clone()
            return fn(local.store, path)

        futures = {pool.submit(run, p): p for p in paths}
        done, pending = wait(futures, timeout=max(0.0, deadline - time.monotonic()))
        pool.shutdown(wait=False, cancel_futures=True)
        ok: dict[str, T] = {}
        skipped: dict[str, str] = {futures[f]: "time_budget" for f in pending}
        for path in paths:
            fut = next((f for f in done if futures[f] == path), None)
            if fut is None:
                continue
            try:
                ok[path] = fut.result()
            except HTTPException:
                skipped[path] = "unreadable"
            except Exception as exc:
                logger.warning("state_read_failed", state_path=path, error=type(exc).__name__)
                skipped[path] = "read_error"
        return ok, skipped

    def other_states_resources(
        self, ref: StateRef, max_states: int, deadline: float | None = None
    ) -> tuple[dict[str, list[dict[str, Any]]], int]:
        """Resource items of the other current states of the project (newest first, up to the cap)."""
        started = time.monotonic()
        candidates = [
            s.get("path", DEFAULT_PATH)
            for s in self.project_states(ref.project, ref.workspace)
            if s.get("path", DEFAULT_PATH) != ref.path
        ]
        ok, skipped = self.fetch_parallel(
            candidates[:max_states],
            lambda store, p: plain(store.list_resources(StateRef(ref.project, ref.workspace, p))),
            deadline,
        )
        self._log_cross_state("aws_resources", ref, len(ok), len(skipped), started)
        return ok, len(candidates)

    def project_graph_states(
        self, ref: StateRef, max_states: int, deadline: float | None = None
    ) -> tuple[list[tuple[str, ParsedState]], int, dict[str, str]]:
        """Parses the current states of a project from S3, outside the shared cache."""
        started = time.monotonic()
        summaries = {s.get("path", DEFAULT_PATH): s for s in self.project_states(ref.project, ref.workspace)}
        paths = list(summaries)

        def read(store: Store, path: str) -> ParsedState:
            s = summaries[path]
            item = store.get_version(
                StateRef(ref.project, ref.workspace, path), s["last_modified"], s["current_version_id"]
            )
            if item is None:
                raise HTTPException(404, "current version not found")
            return self.read_state(plain(item))

        ok, skipped = self.fetch_parallel(paths[:max_states], read, deadline)
        self._log_cross_state("project_graph", ref, len(ok), len(skipped), started)
        return [(p, ok[p]) for p in paths if p in ok], len(paths), skipped

    @staticmethod
    def _log_cross_state(kind: str, ref: StateRef, checked: int, skipped: int, started: float) -> None:
        logger.info(
            "cross_state_read",
            kind=kind,
            project=ref.project,
            states_checked=checked,
            states_skipped=skipped,
            duration_ms=int((time.monotonic() - started) * 1000),
        )

    def summaries(self) -> list[dict[str, Any]]:
        """All summaries, newest first (GSI1)."""
        items: list[dict[str, Any]] = []
        kwargs: dict[str, Any] = {
            "IndexName": "GSI1",
            "KeyConditionExpression": Key("GSI1PK").eq("SUMMARY"),
            "ScanIndexForward": False,
        }
        while True:
            r = self.store.table.query(**kwargs)
            items += r["Items"]
            if "LastEvaluatedKey" not in r:
                return [plain(i) for i in items]
            kwargs["ExclusiveStartKey"] = r["LastEvaluatedKey"]

    def activity(self, ref: StateRef, days: int = 14) -> list[int]:
        today = self.now().date()
        from datetime import timedelta

        start = (today - timedelta(days=days - 1)).isoformat()
        r = self.store.table.query(
            KeyConditionExpression=Key("PK").eq(ref.pk)
            & Key("SK").between(f"ACT#{start}", f"ACT#{today.isoformat()}~")
        )
        by_day = {str(i["SK"])[4:]: int(plain(i.get("versions", 0))) for i in r["Items"]}
        return [by_day.get((today - timedelta(days=days - 1 - n)).isoformat(), 0) for n in range(days)]
