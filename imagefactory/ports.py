"""Storage interfaces.

The service layer only depends on these protocols, which keeps the business
rules (billing, redemption, idempotency) testable with an in-memory fake and no
database.
"""
from __future__ import annotations

from contextlib import AbstractContextManager
from datetime import datetime
from typing import List, Optional, Protocol, Sequence, Tuple

from .models import CodeRecord, GalleryItem, TaskRecord, UserRecord


class Tx(Protocol):
    """One database transaction."""

    def get_user(self, username: str, for_update: bool = False) -> Optional[UserRecord]:
        ...

    def insert_user(
        self, username: str, user_code: str, password_hash: str, credits: int
    ) -> None:
        ...

    def add_credits(self, username: str, delta: int) -> Optional[int]:
        """Add credits and return the new balance, or None if the user is gone."""

    def deduct_credits(self, username: str, amount: int) -> Optional[int]:
        """Atomically subtract credits if the balance is sufficient.

        Returns the new balance, or None when the balance is too low.
        """

    def insert_ledger(
        self,
        username: str,
        delta: int,
        reason: str,
        balance_after: int,
        *,
        product: Optional[str] = None,
        task_id: Optional[str] = None,
    ) -> None:
        ...

    def get_code(self, code: str, for_update: bool = False) -> Optional[CodeRecord]:
        ...

    def claim_code(self, code: str, username: str) -> bool:
        """Mark a code as used by ``username`` iff it was unused. Atomic."""

    def insert_recharge(
        self, code: str, username: str, credits: int, product: str
    ) -> None:
        ...

    def insert_task(self, task: TaskRecord) -> None:
        ...

    def get_task(self, task_id: str, for_update: bool = False) -> Optional[TaskRecord]:
        ...

    def get_task_by_idempotency(
        self, username: str, key: str
    ) -> Optional[TaskRecord]:
        ...

    def set_provider_task_id(self, task_id: str, provider_task_id: str) -> bool:
        ...

    def transition_task(
        self,
        task_id: str,
        from_statuses: Sequence[str],
        to_status: str,
        *,
        image_url: Optional[str] = None,
        failure_reason: Optional[str] = None,
    ) -> bool:
        """Conditional state transition. Returns True iff exactly one row moved."""

    def list_stale_charged(self, cutoff: datetime, limit: int = 50) -> List[TaskRecord]:
        ...

    def list_gallery(
        self, limit: int, offset: int, username: Optional[str] = None
    ) -> List[GalleryItem]:
        ...

    def get_gallery(self, gallery_id: int) -> Optional[GalleryItem]:
        ...

    def insert_gallery(
        self,
        username: str,
        prompt: str,
        image_url: str,
        template: str,
        task_id: str,
    ) -> int:
        ...

    def delete_gallery(self, gallery_id: int, username: str) -> bool:
        ...

    def insert_codes(self, credits: int, batch: int) -> List[str]:
        ...


class Store(Protocol):
    def transaction(self) -> AbstractContextManager[Tx]:
        ...

    def get_user(self, username: str) -> Optional[UserRecord]:
        ...

    def list_gallery(
        self, limit: int, offset: int, username: Optional[str] = None
    ) -> List[GalleryItem]:
        ...

    def get_gallery(self, gallery_id: int) -> Optional[GalleryItem]:
        ...

    def ping(self) -> bool:
        ...


class Provider(Protocol):
    def create_task(self, prompt: str, size: str) -> str:
        ...

    def query_task(self, provider_task_id: str) -> Tuple[str, Optional[str], str]:
        """Return ``(status, image_url, failure_message)``.

        ``status`` is one of ``PENDING``, ``SUCCEEDED`` or ``FAILED``.
        """
