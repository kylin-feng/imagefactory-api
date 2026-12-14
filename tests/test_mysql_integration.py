"""MySQL 8 integration checks.

Skipped unless ``IMGF_TEST_MYSQL=1``. CI starts a real MySQL 8 service for this
file; local runs and the offline matrix never touch a database.
"""
from __future__ import annotations

import os
import threading
import uuid

import pytest

from imagefactory.billing import CreditService
from imagefactory.config import Config
from imagefactory.security import hash_password
from imagefactory.store import MySqlStore

pytestmark = pytest.mark.skipif(
    os.getenv("IMGF_TEST_MYSQL") != "1",
    reason="set IMGF_TEST_MYSQL=1 and point DB_* at a disposable MySQL 8",
)


def mysql_config() -> Config:
    return Config(
        db_host=os.getenv("DB_HOST", "127.0.0.1"),
        db_port=int(os.getenv("DB_PORT", "3306")),
        db_user=os.getenv("DB_USER", "imagefactory"),
        db_password=os.getenv("DB_PASSWORD", "test-password"),
        db_name=os.getenv("DB_NAME", "imagefactory_test"),
        db_auto_migrate=True,
    )


@pytest.fixture(scope="module")
def store():
    instance = MySqlStore(mysql_config())
    instance.ping()  # exercises caching_sha2_password + cryptography
    instance.ensure_schema()
    instance.check_schema()
    return instance


def test_schema_check_succeeds_on_real_mysql(store):
    store.check_schema()


def test_concurrent_redeem_grants_code_once_on_real_mysql(store):
    suffix = uuid.uuid4().hex[:8]
    alice = f"it_alice_{suffix}"
    bob = f"it_bob_{suffix}"
    password_hash = hash_password("secret1", rounds=4)
    with store.transaction() as tx:
        tx.insert_user(alice, uuid.uuid4().hex[:10].upper(), password_hash, 10)
        tx.insert_user(bob, uuid.uuid4().hex[:10].upper(), password_hash, 10)
        code = tx.insert_codes(30, 1)[0]

    credits = CreditService(store, gen_cost=3)
    barrier = threading.Barrier(2)
    results = []

    def worker(username: str) -> None:
        barrier.wait()
        results.append(credits.redeem(username, code))

    threads = [
        threading.Thread(target=worker, args=(alice,)),
        threading.Thread(target=worker, args=(bob,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sum(1 for result in results if result.ok) == 1
    assert store.get_user(alice).credits + store.get_user(bob).credits == 40

    conn = store._connect(autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM recharge_log WHERE code=%s", (code,)
            )
            assert cur.fetchone()[0] == 1
    finally:
        conn.close()
