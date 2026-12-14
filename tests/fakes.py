"""In-memory fakes for offline tests (no database, no network)."""
from __future__ import annotations

import threading
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Dict, List, Optional

from imagefactory.config import Config
from imagefactory.errors import (
    ConflictError,
    DuplicateLedger,
    DuplicateTask,
    DuplicateUser,
)
from imagefactory.models import (
    TASK_CHARGED,
    CodeRecord,
    GalleryItem,
    TaskRecord,
    UserRecord,
)

VALID_IMAGE_URL = (
    "https://dashscope-result-sh.oss-cn-shanghai.aliyuncs.com/"
    "results/example.png?Expires=9999999999"
)


def make_config(**overrides) -> Config:
    values = dict(
        bailian_api_key="test-key",
        jwt_secret="j" * 40,
        admin_secret="a" * 40,
        init_credits=10,
        gen_cost=3,
        register_limit_per_hour=1000,
        generate_limit_per_hour=1000,
        redeem_limit_per_hour=1000,
        poll_limit_per_minute=10000,
        allowed_origins=("http://localhost:5173",),
        public_base_url="https://img.example.com",
        log_level="DEBUG",
    )
    values.update(overrides)
    return Config(**values)


class FakeTx:
    def __init__(self, store: "FakeStore") -> None:
        self.store = store

    def get_user(self, username: str, for_update: bool = False) -> Optional[UserRecord]:
        if for_update:
            self.store.locked_user_reads.append(username)
        user = self.store.users.get(username)
        if user is None:
            return None
        return UserRecord(
            username=user.username,
            password_hash=user.password_hash,
            credits=user.credits,
            token_version=user.token_version,
            code=user.code,
        )

    def insert_user(
        self, username: str, user_code: str, password_hash: str, credits: int
    ) -> None:
        if username in self.store.users:
            raise DuplicateUser()
        self.store.users[username] = UserRecord(
            username=username,
            password_hash=password_hash,
            credits=credits,
            token_version=0,
            code=user_code,
        )

    def add_credits(self, username: str, delta: int) -> Optional[int]:
        user = self.store.users.get(username)
        if user is None:
            return None
        user.credits += delta
        return user.credits

    def deduct_credits(self, username: str, amount: int) -> Optional[int]:
        user = self.store.users.get(username)
        if user is None or user.credits < amount:
            return None
        user.credits -= amount
        return user.credits

    def insert_ledger(
        self,
        username: str,
        delta: int,
        reason: str,
        balance_after: int,
        *,
        product=None,
        task_id=None,
    ) -> None:
        if task_id is not None and any(
            entry["task_id"] == task_id and entry["reason"] == reason
            for entry in self.store.ledger
        ):
            raise DuplicateLedger()
        self.store.ledger.append(
            {
                "username": username,
                "delta": delta,
                "reason": reason,
                "balance_after": balance_after,
                "product": product,
                "task_id": task_id,
                "created_at": self.store.clock(),
            }
        )

    def get_code(self, code: str, for_update: bool = False) -> Optional[CodeRecord]:
        row = self.store.codes.get(code)
        if row is None:
            return None
        return CodeRecord(
            code=row.code, credits=row.credits, product=row.product, used_by=row.used_by
        )

    def claim_code(self, code: str, username: str) -> bool:
        row = self.store.codes.get(code)
        if row is None or row.used_by is not None:
            return False
        row.used_by = username
        row.used_at = self.store.clock()
        return True

    def insert_recharge(
        self, code: str, username: str, credits: int, product: str
    ) -> None:
        if any(entry["code"] == code for entry in self.store.recharges):
            raise ConflictError("充值记录重复")
        self.store.recharges.append(
            {
                "code": code,
                "username": username,
                "credits": credits,
                "product": product,
                "created_at": self.store.clock(),
            }
        )

    def insert_task(self, task: TaskRecord) -> None:
        if task.task_id in self.store.tasks:
            raise DuplicateTask()
        if task.idempotency_key:
            for existing in self.store.tasks.values():
                if (
                    existing.username == task.username
                    and existing.idempotency_key == task.idempotency_key
                ):
                    raise DuplicateTask()
        self.store.tasks[task.task_id] = _copy_task(task)

    def get_task(self, task_id: str, for_update: bool = False) -> Optional[TaskRecord]:
        task = self.store.tasks.get(task_id)
        return _copy_task(task) if task else None

    def get_task_by_idempotency(
        self, username: str, key: str
    ) -> Optional[TaskRecord]:
        for task in self.store.tasks.values():
            if task.username == username and task.idempotency_key == key:
                return _copy_task(task)
        return None

    def set_provider_task_id(self, task_id: str, provider_task_id: str) -> bool:
        task = self.store.tasks.get(task_id)
        if task is None or task.status != TASK_CHARGED:
            return False
        for other in self.store.tasks.values():
            if (
                other.task_id != task_id
                and other.provider_task_id == provider_task_id
            ):
                raise DuplicateTask()
        task.provider_task_id = provider_task_id
        task.updated_at = self.store.clock()
        return True

    def transition_task(
        self,
        task_id: str,
        from_statuses,
        to_status: str,
        *,
        image_url=None,
        failure_reason=None,
    ) -> bool:
        task = self.store.tasks.get(task_id)
        if task is None or task.status not in tuple(from_statuses):
            return False
        task.status = to_status
        if image_url is not None:
            task.image_url = image_url
        if failure_reason is not None:
            task.failure_reason = failure_reason
        task.updated_at = self.store.clock()
        return True

    def list_stale_charged(self, cutoff: datetime, limit: int = 50) -> List[TaskRecord]:
        rows = [
            _copy_task(task)
            for task in self.store.tasks.values()
            if task.status == TASK_CHARGED and _aware(task.created_at) <= _aware(cutoff)
        ]
        rows.sort(key=lambda task: _aware(task.created_at))
        return rows[:limit]

    def list_gallery(
        self, limit: int, offset: int, username: Optional[str] = None
    ) -> List[GalleryItem]:
        rows = [
            item
            for item in self.store.gallery
            if username is None or item.username == username
        ]
        rows.sort(key=lambda item: (item.created_at, item.id), reverse=True)
        return rows[offset : offset + limit]

    def get_gallery(self, gallery_id: int) -> Optional[GalleryItem]:
        for item in self.store.gallery:
            if item.id == gallery_id:
                return item
        return None

    def insert_gallery(
        self,
        username: str,
        prompt: str,
        image_url: str,
        template: str,
        task_id: str,
    ) -> int:
        gallery_id = self.store.next_gallery_id
        self.store.next_gallery_id += 1
        self.store.gallery.append(
            GalleryItem(
                id=gallery_id,
                username=username,
                prompt=prompt,
                image_url=image_url,
                template=template,
                task_id=task_id,
                created_at=self.store.clock(),
            )
        )
        return gallery_id

    def delete_gallery(self, gallery_id: int, username: str) -> bool:
        for index, item in enumerate(self.store.gallery):
            if item.id == gallery_id and item.username == username:
                del self.store.gallery[index]
                return True
        return False

    def insert_codes(self, credits: int, batch: int) -> List[str]:
        codes = []
        for _ in range(batch):
            code = f"FAKE{self.store.next_code_id:08d}"
            self.store.next_code_id += 1
            self.store.codes[code] = CodeRecord(
                code=code, credits=credits, product="imagefactory"
            )
            codes.append(code)
        return codes


class FakeStore:
    def __init__(self, clock=None) -> None:
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.lock = threading.RLock()
        self.users: Dict[str, UserRecord] = {}
        self.tasks: Dict[str, TaskRecord] = {}
        self.codes: Dict[str, CodeRecord] = {}
        self.recharges: List[dict] = []
        self.ledger: List[dict] = []
        self.gallery: List[GalleryItem] = []
        self.next_gallery_id = 1
        self.next_code_id = 1
        self.ping_ok = True
        self.calls = Counter()
        self.locked_user_reads = []

    @contextmanager
    def transaction(self):
        with self.lock:
            self.calls["transaction"] += 1
            yield FakeTx(self)

    def get_user(self, username: str) -> Optional[UserRecord]:
        user = self.users.get(username)
        if user is None:
            return None
        return UserRecord(
            username=user.username,
            password_hash=user.password_hash,
            credits=user.credits,
            token_version=user.token_version,
            code=user.code,
        )

    def list_gallery(
        self, limit: int, offset: int, username: Optional[str] = None
    ) -> List[GalleryItem]:
        with self.lock:
            return FakeTx(self).list_gallery(limit, offset, username)

    def get_gallery(self, gallery_id: int) -> Optional[GalleryItem]:
        with self.lock:
            return FakeTx(self).get_gallery(gallery_id)

    def ping(self) -> bool:
        self.calls["ping"] += 1
        return self.ping_ok

    # test helpers
    def add_user(
        self, username: str, credits: int = 10, password_hash: str = "x", token_version: int = 0
    ) -> UserRecord:
        self.users[username] = UserRecord(
            username=username,
            password_hash=password_hash,
            credits=credits,
            token_version=token_version,
            code=username.upper()[:10].ljust(10, "0"),
        )
        return self.users[username]

    def add_code(self, code: str, credits: int = 30, product: str = "imagefactory"):
        self.codes[code] = CodeRecord(code=code, credits=credits, product=product)

    def add_task(
        self,
        task_id: str,
        username: str,
        *,
        status: str = TASK_CHARGED,
        cost: int = 3,
        provider_task_id: Optional[str] = None,
        image_url: Optional[str] = None,
        created_at: Optional[datetime] = None,
        failure_reason: Optional[str] = None,
    ) -> TaskRecord:
        now = created_at or self.clock()
        task = TaskRecord(
            task_id=task_id,
            username=username,
            cost=cost,
            status=status,
            prompt="test prompt",
            size="1024*1024",
            template="",
            provider_task_id=provider_task_id,
            image_url=image_url,
            failure_reason=failure_reason,
            created_at=now,
            updated_at=now,
        )
        self.tasks[task_id] = task
        return task


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _copy_task(task: TaskRecord) -> TaskRecord:
    return TaskRecord(
        task_id=task.task_id,
        username=task.username,
        cost=task.cost,
        status=task.status,
        prompt=task.prompt,
        size=task.size,
        template=task.template,
        provider_task_id=task.provider_task_id,
        image_url=task.image_url,
        failure_reason=task.failure_reason,
        idempotency_key=task.idempotency_key,
        created_at=task.created_at,
        updated_at=task.updated_at,
    )


class FakeProvider:
    def __init__(self, status: str = "PENDING", image_url: str = VALID_IMAGE_URL):
        self.status = status
        self.image_url = image_url
        self.create_calls = 0
        self.query_calls = 0
        self.fail_create: Optional[Exception] = None
        self.fail_query: Optional[Exception] = None
        self.next_task_id = "dashscope-task"
        self.failure_message = "upstream failed"

    def create_task(self, prompt: str, size: str) -> str:
        self.create_calls += 1
        if self.fail_create:
            raise self.fail_create
        return f"{self.next_task_id}-{self.create_calls}"

    def query_task(self, provider_task_id: str):
        self.query_calls += 1
        if self.fail_query:
            raise self.fail_query
        if self.status == "SUCCEEDED":
            return "SUCCEEDED", self.image_url, ""
        if self.status == "FAILED":
            return "FAILED", None, self.failure_message
        return "PENDING", None, ""


class RacingTx(FakeTx):
    """Simulates losing the idempotency race after the credit deduction."""

    def get_task_by_idempotency(self, username: str, key: str):
        if self.store.race_lookup_misses > 0:
            self.store.race_lookup_misses -= 1
            return None
        return super().get_task_by_idempotency(username, key)

    def insert_task(self, task: TaskRecord) -> None:
        raise DuplicateTask()


class RacingStore(FakeStore):
    """A store whose first idempotency read misses and whose insert collides."""

    def __init__(self, clock=None) -> None:
        super().__init__(clock=clock)
        self.race_lookup_misses = 1

    @contextmanager
    def transaction(self):
        with self.lock:
            self.calls["transaction"] += 1
            before = {name: user.credits for name, user in self.users.items()}
            try:
                yield RacingTx(self)
            except BaseException:
                for name, credits in before.items():
                    if name in self.users:
                        self.users[name].credits = credits
                raise


class ManualClock:
    def __init__(self) -> None:
        self.now = 1_700_000_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds
