"""Business rules: accounts, credit ledger, task state machine and redemption.

Every balance change happens inside one database transaction and is paired with
a ``credits_log`` row.  Task refunds are gated by a conditional state transition
(``charged -> refunded``), which makes them idempotent even under concurrent
polling or a sweeper racing a client.
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, List, Optional

from .errors import (
    AuthenticationError,
    DuplicateTask,
    InsufficientCredits,
    NotFoundError,
)
from .models import (
    TASK_CHARGED,
    TASK_REFUNDED,
    TASK_SUCCEEDED,
    CodeRecord,
    TaskRecord,
    UserRecord,
)
from .ports import Store
from .security import (
    hash_password,
    validate_password,
    validate_username,
    verify_password,
)

logger = logging.getLogger(__name__)

PRODUCT = "imagefactory"
CODE_PRODUCTS = ("global", PRODUCT)

REASON_REGISTER = "register"
REASON_GENERATE = "generate"
REASON_SETTLE = "settle"
REASON_REFUND = "refund"
REASON_REDEEM = "redeem"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class StartResult:
    task: TaskRecord
    duplicate: bool
    balance: int


@dataclass(frozen=True)
class RedeemResult:
    ok: bool
    reason: str
    message: str
    balance: int


class AccountService:
    def __init__(
        self,
        store: Store,
        initial_credits: int,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.store = store
        self.initial_credits = initial_credits
        self._clock = clock

    def register(self, username: str, password: str) -> UserRecord:
        username = validate_username(username)
        validate_password(password)
        password_hash = hash_password(password)
        user_code = uuid.uuid4().hex[:10].upper()
        with self.store.transaction() as tx:
            tx.insert_user(username, user_code, password_hash, self.initial_credits)
            if self.initial_credits:
                tx.insert_ledger(
                    username,
                    self.initial_credits,
                    REASON_REGISTER,
                    self.initial_credits,
                    product=PRODUCT,
                )
        return UserRecord(
            username=username,
            password_hash=password_hash,
            credits=self.initial_credits,
            token_version=0,
            code=user_code,
        )

    def authenticate(self, username: str, password: str) -> Optional[UserRecord]:
        if not username or not password:
            return None
        user = self.store.get_user(username.strip())
        if not user:
            return None
        if not verify_password(password, user.password_hash):
            return None
        return user


class CreditService:
    def __init__(
        self,
        store: Store,
        gen_cost: int,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.store = store
        self.gen_cost = gen_cost
        self._clock = clock

    def start_generation(
        self,
        username: str,
        prompt: str,
        size: str,
        template: str,
        idempotency_key: str = "",
    ) -> StartResult:
        """Pre-charge credits and persist the task in the same transaction.

        If ``idempotency_key`` is supplied and already exists for this user, the
        original task is returned without charging again.
        """
        now = self._clock()
        task = TaskRecord(
            task_id=uuid.uuid4().hex,
            username=username,
            cost=self.gen_cost,
            status=TASK_CHARGED,
            prompt=prompt,
            size=size,
            template=template,
            idempotency_key=idempotency_key or None,
            created_at=now,
            updated_at=now,
        )
        try:
            with self.store.transaction() as tx:
                if idempotency_key:
                    existing = tx.get_task_by_idempotency(username, idempotency_key)
                    if existing is not None:
                        user = tx.get_user(username)
                        return StartResult(
                            task=existing,
                            duplicate=True,
                            balance=user.credits if user else 0,
                        )
                user = tx.get_user(username, for_update=True)
                if user is None:
                    raise AuthenticationError("用户不存在", code="user_not_found")
                if user.credits < self.gen_cost:
                    raise InsufficientCredits(
                        f"积分不足（需要 {self.gen_cost} 积分），请充值"
                    )
                balance = tx.deduct_credits(username, self.gen_cost)
                if balance is None:
                    raise InsufficientCredits(
                        f"积分不足（需要 {self.gen_cost} 积分），请充值"
                    )
                tx.insert_task(task)
                tx.insert_ledger(
                    username,
                    -self.gen_cost,
                    REASON_GENERATE,
                    balance,
                    product=PRODUCT,
                    task_id=task.task_id,
                )
                return StartResult(task=task, duplicate=False, balance=balance)
        except DuplicateTask:
            if not idempotency_key:
                raise
            # Another request with the same key won the race. The failed
            # transaction rolled the charge back, so just return its task.
            with self.store.transaction() as tx:
                existing = tx.get_task_by_idempotency(username, idempotency_key)
                if existing is not None:
                    user = tx.get_user(username)
                    return StartResult(
                        task=existing,
                        duplicate=True,
                        balance=user.credits if user else 0,
                    )
            raise

    def find_idempotent_task(
        self, username: str, idempotency_key: str
    ) -> Optional[TaskRecord]:
        if not idempotency_key:
            return None
        with self.store.transaction() as tx:
            return tx.get_task_by_idempotency(username, idempotency_key)

    def attach_provider_task(self, task_id: str, provider_task_id: str) -> bool:
        with self.store.transaction() as tx:
            task = tx.get_task(task_id, for_update=True)
            if (
                task is None
                or task.status != TASK_CHARGED
                or task.provider_task_id
            ):
                return False
            return tx.set_provider_task_id(task_id, provider_task_id)

    def get_task_for_user(self, task_id: str, username: str) -> TaskRecord:
        with self.store.transaction() as tx:
            task = tx.get_task(task_id)
            if task is None or task.username != username:
                raise NotFoundError("任务不存在", code="task_not_found")
            return task

    def mark_succeeded(self, task_id: str, image_url: str) -> bool:
        with self.store.transaction() as tx:
            changed = tx.transition_task(
                task_id, (TASK_CHARGED,), TASK_SUCCEEDED, image_url=image_url
            )
            if not changed:
                return False
            task = tx.get_task(task_id)
            user = tx.get_user(task.username, for_update=True) if task else None
            if task and user:
                tx.insert_ledger(
                    task.username,
                    0,
                    REASON_SETTLE,
                    user.credits,
                    product=PRODUCT,
                    task_id=task.task_id,
                )
            return True

    def refund(self, task_id: str, reason: str = REASON_REFUND) -> bool:
        """Refund a charged task at most once.

        The conditional ``charged -> refunded`` update is the lock: whichever
        caller wins writes the credits and the ledger row; every other caller
        sees zero rows and does nothing.
        """
        with self.store.transaction() as tx:
            task = tx.get_task(task_id, for_update=True)
            if task is None or task.status != TASK_CHARGED:
                return False
            changed = tx.transition_task(
                task_id,
                (TASK_CHARGED,),
                TASK_REFUNDED,
                failure_reason=reason,
            )
            if not changed:
                return False
            balance = tx.add_credits(task.username, task.cost)
            if balance is None:
                raise AuthenticationError("用户不存在", code="user_not_found")
            tx.insert_ledger(
                task.username,
                task.cost,
                REASON_REFUND,
                balance,
                product=PRODUCT,
                task_id=task.task_id,
            )
            return True

    def refund_stale(
        self, timeout_seconds: int, now: Optional[datetime] = None, limit: int = 50
    ) -> List[str]:
        current = now or self._clock()
        cutoff = current - timedelta(seconds=timeout_seconds)
        with self.store.transaction() as tx:
            stale = tx.list_stale_charged(cutoff, limit)
        refunded = []
        for task in stale:
            try:
                if self.refund(task.task_id, "timeout"):
                    refunded.append(task.task_id)
            except Exception:  # pragma: no cover - defensive, keep sweeping
                logger.exception("failed to refund stale task %s", task.task_id)
        return refunded

    def redeem(self, username: str, code: str) -> RedeemResult:
        with self.store.transaction() as tx:
            row: Optional[CodeRecord] = tx.get_code(code, for_update=True)
            user = tx.get_user(username, for_update=True)
            balance = user.credits if user else 0
            if user is None:
                raise AuthenticationError("用户不存在", code="user_not_found")
            if row is None:
                return RedeemResult(False, "not_found", "激活码不存在", balance)
            if row.used_by:
                if row.used_by == username:
                    return RedeemResult(
                        False, "already_used", "你已使用过该激活码", balance
                    )
                return RedeemResult(False, "used", "该激活码已被使用", balance)
            if row.product not in CODE_PRODUCTS:
                return RedeemResult(
                    False,
                    "wrong_product",
                    f"该激活码仅限 {row.product} 使用",
                    balance,
                )
            if not tx.claim_code(code, username):
                return RedeemResult(False, "used", "该激活码已被使用", balance)
            new_balance = tx.add_credits(username, row.credits)
            if new_balance is None:
                raise AuthenticationError("用户不存在", code="user_not_found")
            tx.insert_recharge(code, username, row.credits, PRODUCT)
            tx.insert_ledger(
                username,
                row.credits,
                REASON_REDEEM,
                new_balance,
                product=PRODUCT,
            )
            return RedeemResult(
                True, "ok", f"充值成功，获得 {row.credits} 积分", new_balance
            )


class AdminService:
    def __init__(self, store: Store) -> None:
        self.store = store

    def create_codes(self, credits: int, batch: int) -> List[str]:
        with self.store.transaction() as tx:
            return tx.insert_codes(credits, batch)
