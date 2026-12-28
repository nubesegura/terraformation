"""Settings shared by every edition. Each edition reads them from its own environment."""

from __future__ import annotations

from pydantic import BaseModel


class Settings(BaseModel):
    state_bucket: str = ""
    lock_alert_minutes: int = 30
    max_state_bytes: int = 40 * 1024 * 1024
    deadline_margin_s: int = 60
