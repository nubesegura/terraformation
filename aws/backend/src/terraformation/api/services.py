"""AWS services of the API: the common ones plus Bedrock and the search of parents across states."""

from __future__ import annotations

import time
from typing import Any

from aws_lambda_powertools import Logger

from terraformation.config import Settings
from terraformation.graph import CONTEXT_TYPES, default_edges
from terraformation.keys import DEFAULT_PATH
from terraformation.s3io import S3Reader
from terraformation.store import Store, plain
from terraformation_core.api import services as core
from terraformation_core.names import StateRef

logger = Logger(service="api")


class Services(core.Services):
    """Bundles configuration, DynamoDB and S3 (replaceable in tests)."""

    settings: Settings
    store: Store

    def __init__(self, settings: Settings, store: Store, s3: S3Reader, bedrock: Any = None) -> None:
        super().__init__(
            settings,
            store,
            s3,
            logger=logger,
            default_path=DEFAULT_PATH,
            edges_of=default_edges,
            context_types=CONTEXT_TYPES,
        )
        self.s3 = s3
        self.bedrock = bedrock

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
