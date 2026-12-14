import threading

import pytest

from imagefactory.billing import (
    REASON_GENERATE,
    REASON_REDEEM,
    REASON_REFUND,
    REASON_REGISTER,
    REASON_SETTLE,
    AccountService,
    AdminService,
    CreditService,
)
from imagefactory.errors import (
    AuthenticationError,
    DuplicateUser,
    InsufficientCredits,
    NotFoundError,
)

from .fakes import FakeStore, RacingStore


@pytest.fixture
def store(date_clock):
    return FakeStore(clock=date_clock)


@pytest.fixture
def accounts(store, date_clock):
    return AccountService(store, initial_credits=10, clock=date_clock)


@pytest.fixture
def credits(store, date_clock):
    return CreditService(store, gen_cost=3, clock=date_clock)


def test_register_creates_user_and_grant_ledger(store, accounts):
    user = accounts.register("alice", "secret1")
    assert user.credits == 10
    assert user.password_hash.startswith("$2")
    assert user.password_hash != "secret1"
    assert store.users["alice"].credits == 10
    assert len(store.ledger) == 1
    entry = store.ledger[0]
    assert entry["reason"] == REASON_REGISTER
    assert entry["delta"] == 10
    assert entry["balance_after"] == 10
    assert entry["task_id"] is None


def test_register_without_initial_credits_writes_no_ledger(store, date_clock):
    service = AccountService(store, initial_credits=0, clock=date_clock)
    user = service.register("alice", "secret1")
    assert user.credits == 0
    assert store.ledger == []


def test_duplicate_registration_raises(store, accounts):
    accounts.register("alice", "secret1")
    with pytest.raises(DuplicateUser):
        accounts.register("alice", "secret2")
    assert len(store.users) == 1
    assert len(store.ledger) == 1


def test_authenticate(store, accounts):
    accounts.register("alice", "secret1")
    assert accounts.authenticate("alice", "secret1").username == "alice"
    assert accounts.authenticate("alice", "wrong-pass") is None
    assert accounts.authenticate("nobody", "secret1") is None
    assert accounts.authenticate("", "secret1") is None


def test_start_generation_precharges_and_writes_ledger(store, accounts, credits):
    accounts.register("alice", "secret1")
    result = credits.start_generation("alice", "a cat", "1024*1024", "tv")
    assert result.duplicate is False
    assert result.balance == 7
    assert store.users["alice"].credits == 7
    task = store.tasks[result.task.task_id]
    assert task.status == "charged"
    assert task.cost == 3
    assert task.prompt == "a cat"
    assert task.template == "tv"
    ledger = [entry for entry in store.ledger if entry["reason"] == REASON_GENERATE]
    assert len(ledger) == 1
    assert ledger[0]["delta"] == -3
    assert ledger[0]["balance_after"] == 7
    assert ledger[0]["task_id"] == result.task.task_id


def test_start_generation_rejects_insufficient_credits(store, accounts, credits):
    store.add_user("bob", credits=2)
    with pytest.raises(InsufficientCredits):
        credits.start_generation("bob", "a cat", "1024*1024", "")
    assert store.users["bob"].credits == 2
    assert store.tasks == {}
    assert store.ledger == []


def test_start_generation_unknown_user(store, credits):
    with pytest.raises(AuthenticationError):
        credits.start_generation("ghost", "a cat", "1024*1024", "")


def test_idempotency_key_returns_original_task_without_charging(store, accounts, credits):
    accounts.register("alice", "secret1")
    first = credits.start_generation("alice", "a cat", "1024*1024", "", "key-1")
    second = credits.start_generation("alice", "a different cat", "1280*720", "", "key-1")
    assert first.duplicate is False
    assert second.duplicate is True
    assert second.task.task_id == first.task.task_id
    assert second.balance == 7
    assert store.users["alice"].credits == 7
    assert len(store.tasks) == 1
    assert len([e for e in store.ledger if e["reason"] == REASON_GENERATE]) == 1


def test_concurrent_idempotency_charges_once(store, accounts, credits):
    accounts.register("alice", "secret1")
    results = []
    errors = []
    barrier = threading.Barrier(8)

    def worker():
        try:
            barrier.wait()
            results.append(
                credits.start_generation("alice", "cat", "1024*1024", "", "same-key")
            )
        except Exception as exc:  # pragma: no cover - failure detail
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    assert len(results) == 8
    assert len({result.task.task_id for result in results}) == 1
    assert store.users["alice"].credits == 7
    assert len(store.tasks) == 1
    assert len([e for e in store.ledger if e["reason"] == REASON_GENERATE]) == 1


def test_duplicate_task_rolls_back_the_charge(store, accounts, credits, date_clock):
    racing = RacingStore(clock=date_clock)
    racing.add_user("alice", credits=10)
    existing = racing.add_task("e" * 32, "alice")
    existing.idempotency_key = "race-key"
    service = CreditService(racing, gen_cost=3, clock=date_clock)

    result = service.start_generation("alice", "cat", "1024*1024", "", "race-key")
    assert result.duplicate is True
    assert result.task.task_id == existing.task_id
    assert racing.users["alice"].credits == 10
    assert [e for e in racing.ledger if e["reason"] == REASON_GENERATE] == []


def test_attach_provider_task_only_while_charged(store, accounts, credits):
    accounts.register("alice", "secret1")
    start = credits.start_generation("alice", "cat", "1024*1024", "")
    assert credits.attach_provider_task(start.task.task_id, "dashscope-1") is True
    assert store.tasks[start.task.task_id].provider_task_id == "dashscope-1"
    assert credits.attach_provider_task(start.task.task_id, "dashscope-2") is False


def test_mark_succeeded_is_idempotent_and_writes_settlement(store, accounts, credits):
    accounts.register("alice", "secret1")
    start = credits.start_generation("alice", "cat", "1024*1024", "")
    credits.attach_provider_task(start.task.task_id, "dashscope-1")
    store.locked_user_reads.clear()
    assert credits.mark_succeeded(start.task.task_id, "https://x.aliyuncs.com/a.png")
    assert "alice" in store.locked_user_reads
    assert store.tasks[start.task.task_id].status == "succeeded"
    settle = [e for e in store.ledger if e["reason"] == REASON_SETTLE]
    assert len(settle) == 1
    assert settle[0]["delta"] == 0
    assert credits.mark_succeeded(start.task.task_id, "https://x.aliyuncs.com/b.png") is False
    assert len([e for e in store.ledger if e["reason"] == REASON_SETTLE]) == 1


def test_refund_is_exactly_once(store, accounts, credits):
    accounts.register("alice", "secret1")
    start = credits.start_generation("alice", "cat", "1024*1024", "")
    assert credits.refund(start.task.task_id, "provider_failed") is True
    assert store.tasks[start.task.task_id].status == "refunded"
    assert store.users["alice"].credits == 10
    assert credits.refund(start.task.task_id, "provider_failed") is False
    assert store.users["alice"].credits == 10
    refunds = [e for e in store.ledger if e["reason"] == REASON_REFUND]
    assert len(refunds) == 1
    assert refunds[0]["delta"] == 3
    assert refunds[0]["balance_after"] == 10
    assert credits.mark_succeeded(start.task.task_id, "https://x.aliyuncs.com/a.png") is False


def test_refund_unknown_task_returns_false(store, credits):
    assert credits.refund("missing", "provider_failed") is False


def test_refund_stale_only_refunds_old_charged_tasks(store, accounts, credits, date_clock):
    accounts.register("alice", "secret1")
    old = credits.start_generation("alice", "old", "1024*1024", "")
    date_clock.advance(1801)
    fresh = credits.start_generation("alice", "fresh", "1024*1024", "")
    refunded = credits.refund_stale(1800)
    assert refunded == [old.task.task_id]
    assert store.tasks[old.task.task_id].status == "refunded"
    assert store.tasks[fresh.task.task_id].status == "charged"


def test_redeem_success_updates_balance_and_logs(store, accounts, credits):
    accounts.register("alice", "secret1")
    store.add_code("CODE1234", credits=30)
    result = credits.redeem("alice", "CODE1234")
    assert result.ok is True
    assert result.reason == "ok"
    assert result.balance == 40
    assert store.users["alice"].credits == 40
    assert store.codes["CODE1234"].used_by == "alice"
    assert len(store.recharges) == 1
    ledger = [e for e in store.ledger if e["reason"] == REASON_REDEEM]
    assert len(ledger) == 1
    assert ledger[0]["delta"] == 30
    assert ledger[0]["balance_after"] == 40


def test_redeem_rejects_used_unknown_and_wrong_product(store, accounts, credits):
    accounts.register("alice", "secret1")
    accounts.register("bob", "secret2")
    store.add_code("USED1234", credits=30)
    store.codes["USED1234"].used_by = "bob"
    result = credits.redeem("alice", "USED1234")
    assert result.reason == "used"

    store.add_code("SAME1234", credits=30)
    store.codes["SAME1234"].used_by = "alice"
    assert credits.redeem("alice", "SAME1234").reason == "already_used"
    assert credits.redeem("alice", "MISSING1").reason == "not_found"

    store.add_code("OTHER123", credits=30, product="other-app")
    assert credits.redeem("alice", "OTHER123").reason == "wrong_product"
    assert store.users["alice"].credits == 10
    assert store.recharges == []


def test_concurrent_redeem_grants_code_once(store, accounts, credits):
    accounts.register("alice", "secret1")
    accounts.register("bob", "secret2")
    store.add_code("SHARED12", credits=30)
    results = []
    barrier = threading.Barrier(2)

    def worker(username):
        barrier.wait()
        results.append(credits.redeem(username, "SHARED12"))

    threads = [
        threading.Thread(target=worker, args=("alice",)),
        threading.Thread(target=worker, args=("bob",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sum(1 for result in results if result.ok) == 1
    assert len(store.recharges) == 1
    assert store.users["alice"].credits + store.users["bob"].credits == 50


def test_get_task_for_user_enforces_ownership(store, accounts, credits):
    accounts.register("alice", "secret1")
    accounts.register("bob", "secret2")
    start = credits.start_generation("alice", "cat", "1024*1024", "")
    assert credits.get_task_for_user(start.task.task_id, "alice").username == "alice"
    with pytest.raises(NotFoundError):
        credits.get_task_for_user(start.task.task_id, "bob")
    with pytest.raises(NotFoundError):
        credits.get_task_for_user("f" * 32, "alice")


def test_admin_service_creates_codes_in_one_transaction(store):
    admin = AdminService(store)
    before = store.calls["transaction"]
    codes = admin.create_codes(credits=25, batch=3)
    assert len(codes) == 3
    assert store.calls["transaction"] == before + 1
    for code in codes:
        assert store.codes[code].credits == 25
        assert store.codes[code].product == "imagefactory"


def test_ledger_balance_after_tracks_each_change(store, accounts, credits):
    accounts.register("alice", "secret1")
    start = credits.start_generation("alice", "cat", "1024*1024", "")
    credits.refund(start.task.task_id, "provider_failed")
    store.add_code("CODE5678", credits=5)
    credits.redeem("alice", "CODE5678")
    assert [entry["balance_after"] for entry in store.ledger] == [10, 7, 10, 15]
    assert [entry["delta"] for entry in store.ledger] == [10, -3, 3, 5]
