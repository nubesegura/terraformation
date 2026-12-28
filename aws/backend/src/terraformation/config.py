"""Configuration from environment variables."""

from __future__ import annotations

import os

from terraformation_core.settings import Settings as CoreSettings


class Settings(CoreSettings):
    table_name: str = ""
    enable_plans_api: bool = False
    enable_bedrock: bool = False
    bedrock_model_id: str = ""

    @classmethod
    def from_env(cls) -> Settings:
        env = os.environ
        return cls(
            table_name=env.get("TABLE_NAME", ""),
            state_bucket=env.get("STATE_BUCKET", ""),
            lock_alert_minutes=int(env.get("LOCK_ALERT_MINUTES", "30")),
            max_state_bytes=int(env.get("MAX_STATE_BYTES", str(40 * 1024 * 1024))),
            enable_plans_api=env.get("ENABLE_PLANS_API", "false").lower() == "true",
            enable_bedrock=env.get("ENABLE_BEDROCK", "false").lower() == "true",
            bedrock_model_id=env.get("BEDROCK_MODEL_ID", ""),
        )
