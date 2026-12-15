
import threading

from imagefactory.api import _KeyedLockPool
from imagefactory.archive import ImageArchiver
from imagefactory.errors import ProviderError
from imagefactory.http import Request
from imagefactory.security import hash_password

from .fakes import VALID_IMAGE_URL

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


def add_user(harness, username="alice", credits=10, token_version=0):
    harness.store.add_user(
        username, credits=credits, password_hash="x", token_version=token_version
    )
    return harness.token(username, token_version)


def generate(harness, token, **overrides):
    payload = {"prompt": "a cat", "size": "1024*1024", "template": "photo"}
    payload.update(overrides)
    return harness.post("/api/generate", payload, token=token)


def test_health_ok_and_degraded(harness):
    response = harness.get("/api/health")
    assert response.status == 200
    assert harness.json(response)["status"] == "ok"
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Request-Id"] == "test-request"

    harness.store.ping_ok = False
    degraded = harness.get("/api/health")
    assert degraded.status == 503
    assert harness.json(degraded)["code"] == "db_unavailable"


def test_malformed_target_is_a_400_not_a_500(harness):
    # urlsplit() raises ValueError for an unterminated IPv6 literal; that is a
    # malformed client target, so the router must answer 400 invalid_request.
    response = harness.get("http://[::1/api/health")
    assert response.status == 400
    assert harness.json(response)["code"] == "invalid_request"
    assert response.headers["X-Content-Type-Options"] == "nosniff"


def test_register_login_me_flow(harness):
    response = harness.post(
        "/api/register",
        {"username": "alice", "password": "secret1"},
        client_ip="10.0.0.1",
    )
    assert response.status == 200
    body = harness.json(response)
    assert body["username"] == "alice"
    assert body["credits"] == 10
    token = body["token"]

    me = harness.get("/api/me", token=token)
    assert me.status == 200
    assert harness.json(me) == {"username": "alice", "credits": 10}

    login = harness.post(
        "/api/login",
        {"username": "alice", "password": "secret1"},
        client_ip="10.0.0.2",
    )
    assert login.status == 200
    login_body = harness.json(login)
    assert login_body["token"]
    assert harness.get("/api/me", token=login_body["token"]).status == 200


def test_register_validation_and_duplicate(harness):
    first = harness.post(
        "/api/register",
        {"username": "alice", "password": "secret1"},
        client_ip="10.0.0.1",
    )
    assert first.status == 200

    duplicate = harness.post(
        "/api/register",
        {"username": "alice", "password": "other-secret"},
        client_ip="10.0.0.2",
    )
    assert duplicate.status == 409
    assert harness.json(duplicate)["code"] == "username_taken"

    short = harness.post(
        "/api/register",
        {"username": "bob", "password": "12345"},
        client_ip="10.0.0.3",
    )
    assert short.status == 400
    assert harness.json(short)["code"] == "invalid_password"

    long_password = harness.post(
        "/api/register",
        {"username": "bob", "password": "a" * 73},
        client_ip="10.0.0.4",
    )
    assert long_password.status == 400
    assert harness.json(long_password)["code"] == "invalid_password"

    bad_name = harness.post(
        "/api/register",
        {"username": "bad name", "password": "secret1"},
        client_ip="10.0.0.5",
    )
    assert bad_name.status == 400
    assert harness.json(bad_name)["code"] == "invalid_username"


def test_register_rate_limit(harness_factory):
    harness = harness_factory(register_limit_per_hour=1)
    first = harness.post(
        "/api/register",
        {"username": "alice", "password": "secret1"},
        client_ip="10.0.0.9",
    )
    assert first.status == 200
    second = harness.post(
        "/api/register",
        {"username": "bob", "password": "secret1"},
        client_ip="10.0.0.9",
    )
    assert second.status == 429
    assert second.headers["Retry-After"] == "3600"


def test_login_failures_are_throttled(harness_factory):
    harness = harness_factory(login_max_failures=2, login_window_seconds=60)
    harness.store.add_user(
        "alice", credits=10, password_hash=hash_password("secret1", rounds=4)
    )
    for _ in range(2):
        response = harness.post(
            "/api/login", {"username": "alice", "password": "wrong"}
        )
        assert response.status == 401
    blocked = harness.post("/api/login", {"username": "alice", "password": "wrong"})
    assert blocked.status == 429
    assert blocked.headers["Retry-After"] == "60"

    harness.mono_clock.advance(60)
    assert harness.post(
        "/api/login", {"username": "alice", "password": "wrong"}
    ).status == 401
    assert harness.post(
        "/api/login", {"username": "alice", "password": "secret1"}
    ).status == 200


def test_login_non_string_payload_does_not_crash(harness):
    response = harness.post(
        "/api/login", {"username": 123, "password": ["secret1"]}
    )
    assert response.status == 401
    assert harness.json(response)["code"] == "invalid_credentials"


def test_me_requires_valid_token_and_matching_version(harness):
    missing = harness.get("/api/me")
    assert missing.status == 401
    assert missing.headers["WWW-Authenticate"] == "Bearer"

    assert harness.get("/api/me", token="garbage").status == 401

    harness.store.add_user("alice", credits=10, token_version=2)
    stale = harness.get("/api/me", token=harness.token("alice", 0))
    assert stale.status == 401
    assert harness.json(stale)["code"] == "token_revoked"


def test_generate_requires_auth_and_validates_input(harness):
    assert generate(harness, None).status == 401
    token = add_user(harness)
    assert generate(harness, token, prompt="").status == 400
    assert generate(harness, token, size="800*800").status == 400
    assert generate(harness, token, prompt="x" * 801).status == 400
    assert generate(harness, token, template="x" * 65).status == 400
    assert harness.store.tasks == {}


def test_generate_success(harness):
    token = add_user(harness)
    response = generate(harness, token)
    assert response.status == 200
    body = harness.json(response)
    assert len(body["task_id"]) == 32
    assert body["credits"] == 7
    assert body["status"] == "pending"
    assert body["template"] == "photo"
    task = harness.store.tasks[body["task_id"]]
    assert task.status == "charged"
    assert task.provider_task_id == "dashscope-task-1"
    assert harness.provider.create_calls == 1
    ledger = [entry for entry in harness.store.ledger if entry["reason"] == "generate"]
    assert ledger[0]["delta"] == -3
    assert ledger[0]["balance_after"] == 7
    assert ledger[0]["task_id"] == body["task_id"]


def test_generate_insufficient_credits_releases_rate_slot(harness_factory):
    harness = harness_factory(generate_limit_per_hour=1)
    token = add_user(harness, credits=2)
    response = generate(harness, token)
    assert response.status == 402
    assert harness.json(response)["code"] == "no_credits"
    assert harness.store.tasks == {}
    assert harness.provider.create_calls == 0

    harness.store.users["alice"].credits = 10
    retry = generate(harness, token)
    assert retry.status == 200
    assert harness.json(retry)["credits"] == 7


def test_empty_prompts_do_not_consume_generation_quota(harness_factory):
    harness = harness_factory(generate_limit_per_hour=2)
    token = add_user(harness, credits=100)
    for _ in range(10):
        assert generate(harness, token, prompt="").status == 400
    assert generate(harness, token).status == 200
    assert generate(harness, token).status == 200
    assert generate(harness, token).status == 429


def test_generate_rate_limit_window(harness_factory):
    harness = harness_factory(generate_limit_per_hour=1)
    token = add_user(harness, credits=100)
    assert generate(harness, token).status == 200
    blocked = generate(harness, token)
    assert blocked.status == 429
    assert blocked.headers["Retry-After"] == "3600"
    harness.mono_clock.advance(3601)
    assert generate(harness, token).status == 200


def test_generate_provider_failure_refunds_and_releases_slot(harness_factory):
    harness = harness_factory(generate_limit_per_hour=1)
    token = add_user(harness)
    harness.provider.fail_create = ProviderError("secret upstream detail")
    failed = generate(harness, token)
    assert failed.status == 502
    assert harness.json(failed)["code"] == "provider_error"
    assert "secret upstream detail" not in harness.json(failed)["error"]
    assert harness.store.users["alice"].credits == 10
    task = list(harness.store.tasks.values())[0]
    assert task.status == "refunded"
    assert [e for e in harness.store.ledger if e["reason"] == "refund"]

    harness.provider.fail_create = None
    assert generate(harness, token).status == 200


def test_generate_idempotency_key(harness_factory):
    harness = harness_factory(generate_limit_per_hour=1)
    token = add_user(harness)
    headers = {"Idempotency-Key": "key-1"}
    first = harness.post(
        "/api/generate",
        {"prompt": "a cat", "size": "1024*1024"},
        token=token,
        headers=headers,
    )
    assert first.status == 200
    first_body = harness.json(first)
    second = harness.post(
        "/api/generate",
        {"prompt": "another cat", "size": "1280*720"},
        token=token,
        headers=headers,
    )
    assert second.status == 200
    second_body = harness.json(second)
    assert second_body["idempotent"] is True
    assert second_body["task_id"] == first_body["task_id"]
    assert second_body["status"] == "pending"
    assert harness.store.users["alice"].credits == 7
    assert harness.provider.create_calls == 1

    third = harness.post(
        "/api/generate",
        {"prompt": "cat"},
        token=token,
        headers={"Idempotency-Key": "key-2"},
    )
    assert third.status == 429

    invalid = harness.post(
        "/api/generate",
        {"prompt": "cat"},
        token=token,
        headers={"Idempotency-Key": "bad key"},
    )
    assert invalid.status == 400
    assert harness.json(invalid)["code"] == "invalid_idempotency_key"


def test_keyed_lock_pool_falls_back_at_capacity_and_cleans_up():
    pool = _KeyedLockPool(max_entries=1)
    entered = threading.Event()
    release = threading.Event()

    def holder():
        with pool.hold("alice"):
            entered.set()
            assert release.wait(5)

    holder_thread = threading.Thread(target=holder)
    holder_thread.start()
    assert entered.wait(5)
    try:
        done = threading.Event()

        def other():
            with pool.hold("bob"):
                done.set()

        other_thread = threading.Thread(target=other)
        other_thread.start()
        assert done.wait(2), "capacity fallback must not block other keys"
        other_thread.join(2)
    finally:
        release.set()
        holder_thread.join(5)
    assert pool._entries == {}


def test_idempotency_locks_are_per_user(harness_factory):
    # Two different users reusing the same Idempotency-Key must not queue
    # behind one global lock.
    harness = harness_factory()
    alice_token = add_user(harness, "alice", credits=10)
    bob_token = add_user(harness, "bob", credits=10)
    entered = threading.Event()
    release = threading.Event()
    original = harness.services.credits.find_idempotent_task

    def blocking_find(username, key):
        if username == "alice":
            entered.set()
            assert release.wait(5)
        return original(username, key)

    harness.services.credits.find_idempotent_task = blocking_find

    alice_result = []
    alice_thread = threading.Thread(
        target=lambda: alice_result.append(
            harness.post(
                "/api/generate",
                {"prompt": "cat"},
                token=alice_token,
                headers={"Idempotency-Key": "shared-key"},
            )
        )
    )
    alice_thread.start()
    assert entered.wait(5)

    bob_result = []
    bob_thread = threading.Thread(
        target=lambda: bob_result.append(
            harness.post(
                "/api/generate",
                {"prompt": "dog"},
                token=bob_token,
                headers={"Idempotency-Key": "shared-key"},
            )
        )
    )
    bob_thread.start()
    bob_thread.join(timeout=2)
    finished_without_alice = not bob_thread.is_alive()
    release.set()
    alice_thread.join(timeout=5)

    assert finished_without_alice, "another user blocked on the same key"
    assert alice_result[0].status == 200
    assert bob_result[0].status == 200
    # Reference-counted cleanup: nothing is kept after both requests finish.
    assert harness.api._keyed_generate_locks._entries == {}


def test_concurrent_same_idempotency_key_returns_one_task(harness_factory):
    harness = harness_factory(generate_limit_per_hour=1)
    token = add_user(harness)
    barrier = threading.Barrier(2)
    results = []
    errors = []

    def worker():
        try:
            barrier.wait()
            results.append(
                harness.post(
                    "/api/generate",
                    {"prompt": "cat"},
                    token=token,
                    headers={"Idempotency-Key": "same-key"},
                )
            )
        except Exception as exc:  # pragma: no cover - diagnostic
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    assert sorted(response.status for response in results) == [200, 200]
    task_ids = {harness.json(response)["task_id"] for response in results}
    assert len(task_ids) == 1
    assert harness.store.users["alice"].credits == 7
    assert harness.provider.create_calls == 1


def test_task_requires_auth_and_ownership(harness):
    token = add_user(harness)
    created = harness.json(generate(harness, token))["task_id"]
    bob_token = add_user(harness, "bob", credits=10)

    assert harness.get(f"/api/task?id={created}").status == 401
    bad = harness.get("/api/task?id=not-a-task", token=token)
    assert bad.status == 400
    assert harness.json(bad)["code"] == "invalid_task_id"
    foreign = harness.get(f"/api/task?id={created}", token=bob_token)
    assert foreign.status == 404
    assert harness.json(foreign)["code"] == "task_not_found"
    missing = harness.get("/api/task?id=" + "f" * 32, token=token)
    assert missing.status == 404


def test_task_pending_done_and_settlement(harness):
    token = add_user(harness)
    task_id = harness.json(generate(harness, token))["task_id"]

    pending = harness.get(f"/api/task?id={task_id}", token=token)
    assert pending.status == 200
    assert harness.json(pending)["status"] == "pending"

    harness.provider.status = "SUCCEEDED"
    done = harness.get(f"/api/task?id={task_id}", token=token)
    assert done.status == 200
    body = harness.json(done)
    assert body["status"] == "done"
    assert body["url"] == VALID_IMAGE_URL
    assert harness.store.tasks[task_id].status == "succeeded"
    assert len([e for e in harness.store.ledger if e["reason"] == "settle"]) == 1

    again = harness.get(f"/api/task?id={task_id}", token=token)
    assert harness.json(again)["status"] == "done"
    assert len([e for e in harness.store.ledger if e["reason"] == "settle"]) == 1


def test_task_failure_refunds_exactly_once(harness):
    token = add_user(harness)
    task_id = harness.json(generate(harness, token))["task_id"]
    harness.provider.status = "FAILED"

    failed = harness.get(f"/api/task?id={task_id}", token=token)
    assert failed.status == 200
    body = harness.json(failed)
    assert body["status"] == "failed"
    assert body["refunded"] is True
    assert harness.store.users["alice"].credits == 10
    assert harness.store.tasks[task_id].status == "refunded"
    assert len([e for e in harness.store.ledger if e["reason"] == "refund"]) == 1

    again = harness.get(f"/api/task?id={task_id}", token=token)
    assert harness.json(again)["refunded"] is True
    assert harness.store.users["alice"].credits == 10
    assert len([e for e in harness.store.ledger if e["reason"] == "refund"]) == 1


def test_task_provider_error_keeps_task_charged(harness):
    token = add_user(harness)
    task_id = harness.json(generate(harness, token))["task_id"]
    harness.provider.fail_query = ProviderError("network down")

    failed = harness.get(f"/api/task?id={task_id}", token=token)
    assert failed.status == 502
    assert harness.json(failed)["code"] == "provider_error"
    assert harness.store.tasks[task_id].status == "charged"
    assert harness.store.users["alice"].credits == 7

    harness.provider.fail_query = None
    harness.provider.status = "SUCCEEDED"
    assert harness.json(harness.get(f"/api/task?id={task_id}", token=token))["status"] == "done"


def test_task_timeout_is_refunded_by_sweeper(harness):
    token = add_user(harness)
    task_id = harness.json(generate(harness, token))["task_id"]
    harness.date_clock.advance(1801)
    refunded = harness.services.credits.refund_stale(1800)
    assert refunded == [task_id]

    body = harness.json(harness.get(f"/api/task?id={task_id}", token=token))
    assert body["status"] == "failed"
    assert body["refunded"] is True
    assert harness.store.users["alice"].credits == 10


def test_gallery_public_and_private(harness):
    alice = add_user(harness)
    add_user(harness, "bob", credits=10)
    with harness.store.transaction() as tx:
        tx.insert_gallery("alice", "public prompt", VALID_IMAGE_URL, "photo", "t" * 32)
        tx.insert_gallery("bob", "bob prompt", VALID_IMAGE_URL, "", "b" * 32)

    mine_without_token = harness.get("/api/gallery?mine=1")
    assert mine_without_token.status == 401

    public = harness.get("/api/gallery")
    assert public.status == 200
    items = harness.json(public)["items"]
    assert len(items) == 2
    assert all("username" not in item for item in items)

    mine = harness.get("/api/gallery?mine=1", token=alice)
    assert mine.status == 200
    mine_items = harness.json(mine)["items"]
    assert len(mine_items) == 1
    assert mine_items[0]["username"] == "alice"


def test_gallery_pagination_and_disabled(harness_factory):
    harness = harness_factory(public_gallery=False)
    assert harness.get("/api/gallery").status == 403
    token = add_user(harness)
    with harness.store.transaction() as tx:
        for index in range(2):
            tx.insert_gallery(
                "alice", f"p{index}", VALID_IMAGE_URL, "", f"{index:032x}"
            )
    assert harness.get("/api/gallery?mine=1&limit=101", token=token).status == 400
    limited = harness.get("/api/gallery?mine=1&limit=1&offset=1", token=token)
    assert len(harness.json(limited)["items"]) == 1


def test_gallery_delete_is_owner_only(harness):
    alice = add_user(harness)
    bob = add_user(harness, "bob", credits=10)
    with harness.store.transaction() as tx:
        gallery_id = tx.insert_gallery(
            "alice", "prompt", VALID_IMAGE_URL, "", "t" * 32
        )
    assert harness.delete(f"/api/gallery?id={gallery_id}").status == 401
    assert harness.delete(f"/api/gallery?id={gallery_id}", token=bob).status == 404
    assert harness.delete(f"/api/gallery?id={gallery_id}", token=alice).status == 200
    assert harness.store.gallery == []


def test_save_gallery_requires_succeeded_owned_task(harness):
    token = add_user(harness)
    task_id = harness.json(generate(harness, token))["task_id"]

    not_ready = harness.post(
        "/api/save-gallery", {"task_id": task_id}, token=token
    )
    assert not_ready.status == 409
    assert harness.json(not_ready)["code"] == "task_not_succeeded"

    missing = harness.post("/api/save-gallery", {}, token=token)
    assert missing.status == 400
    assert harness.json(missing)["code"] == "invalid_task_id"

    harness.provider.status = "SUCCEEDED"
    harness.get(f"/api/task?id={task_id}", token=token)

    saved = harness.post(
        "/api/save-gallery",
        {"task_id": task_id, "prompt": "custom prompt"},
        token=token,
    )
    assert saved.status == 200
    gallery_id = harness.json(saved)["id"]
    item = harness.store.gallery[0]
    assert item.id == gallery_id
    assert item.prompt == "custom prompt"
    assert item.image_url == VALID_IMAGE_URL

    mismatch = harness.post(
        "/api/save-gallery",
        {"task_id": task_id, "image_url": "https://evil.example/x.png"},
        token=token,
    )
    assert mismatch.status == 400
    assert harness.json(mismatch)["code"] == "image_url_mismatch"

    too_long = harness.post(
        "/api/save-gallery",
        {"task_id": task_id, "prompt": "x" * 801},
        token=token,
    )
    assert too_long.status == 400

    bob = add_user(harness, "bob", credits=10)
    foreign = harness.post(
        "/api/save-gallery", {"task_id": task_id}, token=bob
    )
    assert foreign.status == 404


def test_redeem_endpoint(harness):
    token = add_user(harness)
    harness.store.add_code("CODE1234", credits=30)

    success = harness.post("/api/redeem", {"code": "code1234"}, token=token)
    assert success.status == 200
    body = harness.json(success)
    assert body["ok"] is True
    assert body["credits"] == 40

    again = harness.post("/api/redeem", {"code": "CODE1234"}, token=token)
    assert again.status == 400
    assert harness.json(again)["reason"] == "already_used"

    unknown = harness.post("/api/redeem", {"code": "MISSING1"}, token=token)
    assert unknown.status == 400
    assert harness.json(unknown)["reason"] == "not_found"

    invalid = harness.post("/api/redeem", {"code": "x"}, token=token)
    assert invalid.status == 400
    assert harness.json(invalid)["code"] == "invalid_code"

    assert harness.post("/api/redeem", {"code": "CODE1234"}).status == 401


def test_admin_create_code_validation_and_no_cors(harness):
    wrong = harness.post(
        "/api/admin/create-code",
        {},
        headers={"X-Admin-Secret": "wrong", "Origin": "http://localhost:5173"},
    )
    assert wrong.status == 403
    assert "Access-Control-Allow-Origin" not in wrong.headers

    correct_headers = {
        "X-Admin-Secret": harness.config.admin_secret,
        "Origin": "http://localhost:5173",
    }
    success = harness.post("/api/admin/create-code", {}, headers=correct_headers)
    assert success.status == 200
    codes = harness.json(success)["codes"]
    assert len(codes) == 1
    assert "Access-Control-Allow-Origin" not in success.headers

    for payload in (
        {"batch": "x"},
        {"batch": 0},
        {"batch": 51},
        {"credits": 0},
        {"credits": -5},
        {"credits": "x"},
    ):
        bad = harness.post(
            "/api/admin/create-code", payload, headers=correct_headers
        )
        assert bad.status == 400, payload

    assert harness.get("/api/admin/create-code").status == 404


def test_admin_bruteforce_is_throttled(harness_factory):
    harness = harness_factory(admin_max_failures=2, admin_window_seconds=60)
    for _ in range(2):
        assert harness.post(
            "/api/admin/create-code", {}, headers={"X-Admin-Secret": "wrong"}
        ).status == 403
    blocked = harness.post(
        "/api/admin/create-code",
        {},
        headers={"X-Admin-Secret": harness.config.admin_secret},
    )
    assert blocked.status == 429


def test_cors_behaviour(harness):
    allowed = harness.get(
        "/api/health", headers={"Origin": "http://localhost:5173"}
    )
    assert allowed.headers["Access-Control-Allow-Origin"] == "http://localhost:5173"
    assert allowed.headers["Vary"] == "Origin"

    denied = harness.get("/api/health", headers={"Origin": "https://evil.example"})
    assert "Access-Control-Allow-Origin" not in denied.headers

    preflight = harness.request(
        "OPTIONS",
        "/api/generate",
        headers={"Origin": "http://localhost:5173"},
    )
    assert preflight.status == 204
    assert preflight.headers["Access-Control-Allow-Origin"] == "http://localhost:5173"
    assert "POST" in preflight.headers["Access-Control-Allow-Methods"]


def test_unknown_routes_and_query_on_post(harness):
    unknown = harness.get("/api/does-not-exist")
    assert unknown.status == 404
    assert harness.json(unknown)["code"] == "not_found"
    assert harness.get("/api/login").status == 404

    login_with_query = harness.post(
        "/api/login?x=1", {"username": "nobody", "password": "secret1"}
    )
    assert login_with_query.status == 401


def test_content_type_and_invalid_json(harness):
    wrong_type = harness.api.handle(
        Request(
            method="POST",
            target="/api/register",
            headers={"Content-Type": "text/plain"},
            body=b'{"username":"alice","password":"secret1"}',
            client_ip="10.0.0.1",
            request_id="r1",
        )
    )
    assert wrong_type.status == 415
    assert harness.json(wrong_type)["code"] == "unsupported_media_type"

    invalid_json = harness.api.handle(
        Request(
            method="POST",
            target="/api/register",
            headers={"Content-Type": "application/json"},
            body=b"{not-json",
            client_ip="10.0.0.2",
            request_id="r2",
        )
    )
    assert invalid_json.status == 400
    assert harness.json(invalid_json)["code"] == "invalid_json"


def test_image_serving(tmp_path, harness):
    archiver = ImageArchiver(
        str(tmp_path / "images"),
        "https://img.example.com",
        downloader=lambda url, limit: PNG,
    )
    harness.services.archiver = archiver
    public_url = archiver.archive("https://x.aliyuncs.com/a.png")
    name = public_url.rsplit("/", 1)[1]

    response = harness.get(f"/images/{name}")
    assert response.status == 200
    assert response.body == PNG
    assert response.content_type == "image/png"
    assert response.headers["Cache-Control"].startswith("public")

    assert harness.get("/images/../../etc/passwd").status == 404
    assert harness.get("/images/" + "a" * 32 + ".png").status == 404

    harness.services.archiver = None
    assert harness.get(f"/images/{name}").status == 404


def test_task_result_can_be_archived(tmp_path, harness):
    archiver = ImageArchiver(
        str(tmp_path / "images"),
        "https://img.example.com",
        downloader=lambda url, limit: PNG,
    )
    harness.services.archiver = archiver
    token = add_user(harness)
    task_id = harness.json(generate(harness, token))["task_id"]
    harness.provider.status = "SUCCEEDED"

    body = harness.json(harness.get(f"/api/task?id={task_id}", token=token))
    assert body["status"] == "done"
    assert body["url"].startswith("https://img.example.com/images/")
    assert harness.store.tasks[task_id].image_url == body["url"]
