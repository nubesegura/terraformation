"""Access to the single DynamoDB table (see docs/DATA_MODEL.md)."""

from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import boto3
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

from terraformation.keys import partition_key
from terraformation_core.models import Instance, StateSummary
from terraformation_core.names import StateRef
from terraformation_core.parser import content_hash
from terraformation_core.store import now_iso

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.service_resource import Table

MAX_ATTRS_PER_RESOURCE = 250
MAX_ATTR_VALUE = 1024
MAX_SCAN_PAGES = 20


def ver_sk(last_modified: str, version_id: str) -> str:
    return f"VERSION#{last_modified}#{version_id}"


def lock_sk(last_modified: str, version_id: str) -> str:
    return f"LOCK#{last_modified}#{version_id}"


def day_of(ts: str) -> str:
    return ts[:10]


def plain(value: Any) -> Any:
    """Decimal → int/float recursivamente (para respuestas JSON)."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [plain(v) for v in value]
    return value


def build_update(
    fields: dict[str, Any], remove: tuple[str, ...] = (), add: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Builds the UpdateExpression with aliases for every name (avoids reserved words)."""
    names: dict[str, str] = {}
    values: dict[str, Any] = {}
    parts: list[str] = []

    def alias(name: str) -> str:
        key = f"#a{len(names)}"
        names[key] = name
        return key

    if fields:
        sets = []
        for n, v in fields.items():
            vk = f":v{len(values)}"
            values[vk] = v
            sets.append(f"{alias(n)} = {vk}")
        parts.append("SET " + ", ".join(sets))
    if remove:
        parts.append("REMOVE " + ", ".join(alias(n) for n in remove))
    if add:
        adds = []
        for n, v in add.items():
            vk = f":v{len(values)}"
            values[vk] = v
            adds.append(f"{alias(n)} {vk}")
        parts.append("ADD " + ", ".join(adds))
    out: dict[str, Any] = {"UpdateExpression": " ".join(parts)}
    if names:
        out["ExpressionAttributeNames"] = names
    if values:
        out["ExpressionAttributeValues"] = values
    return out


class Store:
    def __init__(self, table: Table) -> None:
        self.table = table

    def clone(self) -> Store:
        """A store on its own boto3 resource: resources are not thread-safe, so each worker takes one."""
        region = self.table.meta.client.meta.region_name
        return Store(boto3.session.Session().resource("dynamodb", region_name=region).Table(self.table.name))

    # ---- helpers -------------------------------------------------------------------------
    def _query_all(self, **kwargs: Any) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        while True:
            r = self.table.query(**kwargs)
            items += r["Items"]
            if "LastEvaluatedKey" not in r:
                return items
            kwargs["ExclusiveStartKey"] = r["LastEvaluatedKey"]

    def _tx(self, ops: list[dict[str, Any]]) -> None:
        """TransactWriteItems (the resource client already (de)serializes the values)."""
        prepared = [{name: {**body, "TableName": self.table.name}} for op in ops for name, body in op.items()]
        self.table.meta.client.transact_write_items(TransactItems=prepared)  # type: ignore[arg-type]

    # ---- summary -------------------------------------------------------------------------
    def get_summary(self, ref: StateRef) -> dict[str, Any] | None:
        r = self.table.get_item(Key={"PK": partition_key(ref), "SK": "SUMMARY"})
        item = r.get("Item")
        return plain(item) if item else None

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
        upd = build_update(
            {
                "project": ref.project,
                "workspace": ref.workspace,
                "path": ref.path,
                "current_sort": sort,
                "current_version_id": version_id,
                "last_modified": last_modified,
                "serial": serial,
                "lineage": lineage,
                "terraform_version": terraform_version,
                "resource_count": summary.resource_count,
                "by_type": summary.by_type,
                "by_provider": summary.by_provider,
                "by_module": summary.by_module,
                "outputs_count": outputs,
                "deleted": False,
                "GSI1PK": "SUMMARY",
                "GSI1SK": f"{last_modified}#{ref.sid}",
                "updated_at": now_iso(),
            },
            remove=("deleted_at",),
        )
        upd["ExpressionAttributeValues"][":sort"] = sort
        try:
            self.table.update_item(
                Key={"PK": partition_key(ref), "SK": "SUMMARY"},
                ConditionExpression="attribute_not_exists(current_sort) OR current_sort <= :sort",
                **upd,
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise
        return True

    def mark_deleted(self, ref: StateRef, deleted_at: str) -> None:
        self.table.update_item(
            Key={"PK": partition_key(ref), "SK": "SUMMARY"},
            **build_update(
                {
                    "project": ref.project,
                    "workspace": ref.workspace,
                    "path": ref.path,
                    "deleted": True,
                    "deleted_at": deleted_at,
                    "GSI1PK": "SUMMARY",
                    "GSI1SK": f"{deleted_at}#{ref.sid}",
                    "updated_at": now_iso(),
                }
            ),
        )

    def set_lock_summary(self, ref: StateRef, lock: dict[str, Any] | None, state: str) -> None:
        """Reflects the lock in the summary (``state``: locked | released)."""
        base = {"project": ref.project, "workspace": ref.workspace, "path": ref.path, "lock_state": state}
        if state == "locked" and lock:
            created = lock.get("created") or lock.get("acquired_at", "")
            upd = build_update(
                {
                    **base,
                    "lock_id": lock.get("lock_id", ""),
                    "lock_who": lock.get("who", ""),
                    "lock_operation": lock.get("operation", ""),
                    "lock_created": created,
                    "GSI2PK": "LOCKED",
                    "GSI2SK": f"{lock.get('acquired_s3', created)}#{ref.sid}",
                }
            )
        else:
            upd = build_update(
                base, remove=("GSI2PK", "GSI2SK", "lock_id", "lock_who", "lock_operation", "lock_created")
            )
        self.table.update_item(Key={"PK": partition_key(ref), "SK": "SUMMARY"}, **upd)

    # ---- versions ------------------------------------------------------------------------
    def list_versions(self, ref: StateRef) -> list[dict[str, Any]]:
        """All history entries ordered oldest to newest."""
        items = self._query_all(
            KeyConditionExpression=Key("PK").eq(partition_key(ref)) & Key("SK").begins_with("VERSION#")
        )
        items.sort(key=lambda i: i["sort"])
        return plain(items)  # type: ignore[no-any-return]

    def get_version(self, ref: StateRef, last_modified: str, version_id: str) -> dict[str, Any] | None:
        r = self.table.get_item(Key={"PK": partition_key(ref), "SK": ver_sk(last_modified, version_id)})
        item = r.get("Item")
        return plain(item) if item else None

    def version_exists(self, ref: StateRef, last_modified: str, version_id: str) -> bool:
        r = self.table.get_item(
            Key={"PK": partition_key(ref), "SK": ver_sk(last_modified, version_id)}, ProjectionExpression="PK"
        )
        return "Item" in r

    def put_version(self, ref: StateRef, item: dict[str, Any]) -> bool:
        """Transaction: version item (idempotent) + counters. ``False`` if it already existed."""
        lm = item["last_modified"]
        full = {"PK": partition_key(ref), "SK": ver_sk(lm, item["version_id"]), **item}
        day = day_of(lm)
        ops = [
            {
                "Put": {
                    "Item": full,
                    "ConditionExpression": "attribute_not_exists(PK)",
                }
            },
            {
                "Update": {
                    "Key": {"PK": partition_key(ref), "SK": "SUMMARY"},
                    **build_update(
                        {"project": ref.project, "workspace": ref.workspace, "path": ref.path},
                        add={"version_count": 1},
                    ),
                }
            },
            *self._activity_ops(ref, day, "versions"),
        ]
        try:
            self._tx(ops)
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "TransactionCanceledException":
                reasons = exc.response.get("CancellationReasons", [])
                if reasons and reasons[0].get("Code") == "ConditionalCheckFailed":
                    return False
            raise
        return True

    def _activity_ops(self, ref: StateRef, day: str, field: str) -> list[dict[str, Any]]:
        upd = build_update({}, add={field: 1})
        return [
            {
                "Update": {
                    "Key": {"PK": partition_key(ref), "SK": f"ACT#{day}"},
                    **upd,
                }
            },
            {
                "Update": {
                    "Key": {"PK": "ACTIVITY", "SK": f"DAY#{day}"},
                    **upd,
                }
            },
        ]

    def update_changes(
        self, ref: StateRef, version: dict[str, Any], added: int, removed: int, modified: int
    ) -> None:
        self.table.update_item(
            Key={"PK": partition_key(ref), "SK": ver_sk(version["last_modified"], version["version_id"])},
            ConditionExpression="attribute_exists(PK)",
            **build_update({"added": added, "removed": removed, "modified": modified}),
        )

    def delete_version(self, ref: StateRef, version: dict[str, Any]) -> None:
        sk = ver_sk(version["last_modified"], version["version_id"])
        self.table.delete_item(Key={"PK": partition_key(ref), "SK": sk})
        self.table.update_item(
            Key={"PK": partition_key(ref), "SK": "SUMMARY"},
            **build_update({}, add={"version_count": -1}),
        )

    # ---- resources -----------------------------------------------------------------------
    def sync_resources(self, ref: StateRef, instances: list[Instance], sort: str) -> tuple[int, int]:
        """Leaves the ``RES#`` items equal to ``instances``. Returns (written, deleted)."""
        existing = {
            i["SK"]: i.get("content_hash")
            for i in self._query_all(
                KeyConditionExpression=Key("PK").eq(partition_key(ref)) & Key("SK").begins_with("RES#"),
                ProjectionExpression="SK, content_hash",
            )
        }
        wanted: dict[str, dict[str, Any]] = {}
        for inst in instances:
            sk = f"RES#{inst.address}"
            attrs = {k: v[:MAX_ATTR_VALUE] for k, v in list(inst.attributes.items())[:MAX_ATTRS_PER_RESOURCE]}
            wanted[sk] = {
                "PK": partition_key(ref),
                "SK": sk,
                "project": ref.project,
                "workspace": ref.workspace,
                "path": ref.path,
                "address": inst.address,
                "type": inst.type,
                "name": inst.name,
                "module": inst.module,
                "provider": inst.provider,
                "mode": inst.mode,
                "index": inst.index or "",
                "attrs": attrs,
                "content_hash": content_hash(inst),
                "version_sort": sort,
                "GSI1PK": f"RTYPE#{inst.type}",
                "GSI1SK": f"{ref.sid}#{inst.address}",
                "GSI2PK": f"RNAME#{inst.name}",
                "GSI2SK": f"{ref.sid}#{inst.address}",
            }
        writes = deletes = 0
        with self.table.batch_writer() as bw:
            for sk, item in wanted.items():
                if existing.get(sk) != item["content_hash"]:
                    bw.put_item(Item=item)
                    writes += 1
            for sk in existing.keys() - wanted.keys():
                bw.delete_item(Key={"PK": partition_key(ref), "SK": sk})
                deletes += 1
        return writes, deletes

    def list_resources(self, ref: StateRef) -> list[dict[str, Any]]:
        """Resources of the current version (``RES#`` items), as stored."""
        return self._query_all(
            KeyConditionExpression=Key("PK").eq(partition_key(ref)) & Key("SK").begins_with("RES#"),
        )

    def clear_resources(self, ref: StateRef) -> int:
        return self.sync_resources(ref, [], "")[1]

    # ---- locks ---------------------------------------------------------------------------
    def list_locks(self, ref: StateRef) -> list[dict[str, Any]]:
        items = self._query_all(
            KeyConditionExpression=Key("PK").eq(partition_key(ref)) & Key("SK").begins_with("LOCK#2")
        )
        items.sort(key=lambda i: i["SK"])
        return plain(items)  # type: ignore[no-any-return]

    def put_lock_history(self, ref: StateRef, item: dict[str, Any]) -> bool:
        full = {"PK": partition_key(ref), "SK": lock_sk(item["acquired_s3"], item["version_id"]), **item}
        ops = [
            {"Put": {"Item": full, "ConditionExpression": "attribute_not_exists(PK)"}},
            *self._activity_ops(ref, day_of(item["acquired_s3"]), "locks"),
        ]
        try:
            self._tx(ops)
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "TransactionCanceledException":
                return False
            raise
        return True

    def update_lock_release(
        self, ref: StateRef, lock: dict[str, Any], released_at: str, duration_s: int
    ) -> None:
        self.table.update_item(
            Key={"PK": partition_key(ref), "SK": lock_sk(lock["acquired_s3"], lock["version_id"])},
            **build_update({"released_at": released_at, "duration_s": duration_s}),
        )

    def get_lock_current(self, ref: StateRef) -> dict[str, Any] | None:
        r = self.table.get_item(Key={"PK": partition_key(ref), "SK": "LOCK#CURRENT"})
        item = r.get("Item")
        return plain(item) if item else None

    def put_lock_current(self, ref: StateRef, item: dict[str, Any]) -> None:
        fields = {k: v for k, v in item.items() if k not in {"PK", "SK"}}
        self.table.put_item(Item={"PK": partition_key(ref), "SK": "LOCK#CURRENT", **fields})

    # ---- lineage / plans -----------------------------------------------------------------
    def link_lineage(self, ref: StateRef, lineage: str) -> None:
        if lineage:
            self.table.put_item(
                Item={
                    "PK": f"LINEAGE#{lineage}",
                    "SK": f"STATE#{ref.sid}",
                    "project": ref.project,
                    "workspace": ref.workspace,
                    "path": ref.path,
                }
            )

    # ---- reads of the API ----------------------------------------------------------------
    def summaries(self) -> list[dict[str, Any]]:
        """All summaries, newest first (GSI1)."""
        items = self._query_all(
            IndexName="GSI1",
            KeyConditionExpression=Key("GSI1PK").eq("SUMMARY"),
            ScanIndexForward=False,
        )
        return plain(items)  # type: ignore[no-any-return]

    def locked_summaries(self) -> list[dict[str, Any]]:
        r = self.table.query(IndexName="GSI2", KeyConditionExpression=Key("GSI2PK").eq("LOCKED"))
        return plain(r["Items"])  # type: ignore[no-any-return]

    def state_activity(self, ref: StateRef, first_day: str, last_day: str) -> dict[str, int]:
        r = self.table.query(
            KeyConditionExpression=Key("PK").eq(partition_key(ref))
            & Key("SK").between(f"ACT#{first_day}", f"ACT#{last_day}~")
        )
        return {str(i["SK"])[4:]: int(plain(i.get("versions", 0))) for i in r["Items"]}

    def activity(self, first_day: str, last_day: str) -> dict[str, dict[str, Any]]:
        r = self.table.query(
            KeyConditionExpression=Key("PK").eq("ACTIVITY")
            & Key("SK").between(f"DAY#{first_day}", f"DAY#{last_day}")
        )
        return {i["SK"][4:]: i for i in plain(r["Items"])}

    def search_pages(
        self,
        *,
        type: str | None,
        name: str | None,
        project: str | None,
        workspace: str | None,
        path: str | None,
        start: dict[str, Any] | None,
    ) -> Iterator[tuple[list[dict[str, Any]], dict[str, Any] | None]]:
        """``type`` uses GSI1, ``name`` GSI2, a full state queries by key; otherwise a bounded Scan."""
        kwargs: dict[str, Any] = {}
        sid_prefix = ""
        if project:
            sid_prefix = f"{project}#{workspace}#" if workspace else f"{project}#"
            if workspace and path:
                sid_prefix += f"{path}#"
        op = "query"
        if type:
            kwargs = {"IndexName": "GSI1", "KeyConditionExpression": Key("GSI1PK").eq(f"RTYPE#{type}")}
            if sid_prefix:
                kwargs["KeyConditionExpression"] &= Key("GSI1SK").begins_with(sid_prefix)
        elif name:
            kwargs = {"IndexName": "GSI2", "KeyConditionExpression": Key("GSI2PK").eq(f"RNAME#{name}")}
            if sid_prefix:
                kwargs["KeyConditionExpression"] &= Key("GSI2SK").begins_with(sid_prefix)
        elif project and workspace and path:
            pk = partition_key(StateRef(project, workspace, path))
            kwargs = {"KeyConditionExpression": Key("PK").eq(pk) & Key("SK").begins_with("RES#")}
        else:
            flt: Any = Attr("SK").begins_with("RES#")
            if project:
                flt &= Attr("project").eq(project)
            kwargs = {"FilterExpression": flt}
            op = "scan"
        pages = 0
        last_key = start
        while True:
            if last_key:
                kwargs["ExclusiveStartKey"] = last_key
            r = getattr(self.table, op)(**kwargs)
            pages += 1
            last_key = r.get("LastEvaluatedKey")
            yield plain(r["Items"]), last_key
            if last_key is None or (op == "scan" and pages >= MAX_SCAN_PAGES):
                return
