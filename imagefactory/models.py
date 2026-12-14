"""Plain data records shared by the store, services and HTTP layer."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

TASK_CHARGED = "charged"
TASK_SUCCEEDED = "succeeded"
TASK_REFUNDED = "refunded"

TASK_STATUSES = (TASK_CHARGED, TASK_SUCCEEDED, TASK_REFUNDED)


@dataclass
class UserRecord:
    username: str
    password_hash: str
    credits: int
    token_version: int = 0
    code: str = ""


@dataclass
class TaskRecord:
    task_id: str
    username: str
    cost: int
    status: str
    prompt: str
    size: str
    template: str = ""
    provider_task_id: Optional[str] = None
    image_url: Optional[str] = None
    failure_reason: Optional[str] = None
    idempotency_key: Optional[str] = None
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class CodeRecord:
    code: str
    credits: int
    product: str
    used_by: Optional[str] = None


@dataclass
class GalleryItem:
    id: int
    username: str
    prompt: str
    image_url: str
    template: str
    task_id: Optional[str]
    created_at: datetime


def isoformat_utc(value: datetime) -> str:
    """Render a naive-UTC or aware datetime as an ISO-8601 ``Z`` string."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.isoformat().replace("+00:00", "Z")
