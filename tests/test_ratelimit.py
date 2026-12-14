import threading

from imagefactory.ratelimit import RateLimiter

from .fakes import ManualClock


def test_reserve_enforces_limit_and_window():
    clock = ManualClock()
    limiter = RateLimiter(clock=clock, sweep_every=1000)
    assert limiter.reserve("k", 2, 60) is not None
    second = limiter.reserve("k", 2, 60)
    assert second is not None
    assert limiter.reserve("k", 2, 60) is None
    clock.advance(60)
    assert limiter.reserve("k", 2, 60) is not None


def test_release_frees_a_slot():
    clock = ManualClock()
    limiter = RateLimiter(clock=clock, sweep_every=1000)
    first = limiter.reserve("k", 1, 60)
    assert first is not None
    assert limiter.reserve("k", 1, 60) is None
    limiter.release(first)
    assert limiter.reserve("k", 1, 60) is not None


def test_release_is_idempotent():
    clock = ManualClock()
    limiter = RateLimiter(clock=clock, sweep_every=1000)
    reservation = limiter.reserve("k", 1, 60)
    limiter.release(reservation)
    limiter.release(reservation)
    limiter.release(None)
    assert limiter.reserve("k", 1, 60) is not None


def test_reset_and_retry_after():
    clock = ManualClock()
    limiter = RateLimiter(clock=clock, sweep_every=1000)
    limiter.reserve("k", 1, 60)
    assert limiter.retry_after("k", 60) == 60
    clock.advance(20)
    assert limiter.retry_after("k", 60) == 40
    limiter.reset("k")
    assert limiter.retry_after("k", 60) == 0
    assert limiter.reserve("k", 1, 60) is not None


def test_invalid_limits_are_rejected():
    limiter = RateLimiter(clock=ManualClock())
    assert limiter.reserve("k", 0, 60) is None
    assert limiter.reserve("k", 1, 0) is None


def test_keys_are_independent():
    limiter = RateLimiter(clock=ManualClock(), sweep_every=1000)
    assert limiter.reserve("a", 1, 60) is not None
    assert limiter.reserve("b", 1, 60) is not None


def test_buckets_are_swept_and_do_not_grow_forever():
    clock = ManualClock()
    limiter = RateLimiter(clock=clock, sweep_every=2)
    for index in range(100):
        assert limiter.reserve(f"old-{index}", 1, 10) is not None
    clock.advance(11)
    for index in range(10):
        limiter.reserve(f"new-{index}", 1, 10)
    assert limiter.size() < 100


def test_concurrent_reservations_do_not_exceed_limit():
    limiter = RateLimiter(clock=ManualClock(), sweep_every=1000)
    granted = []
    lock = threading.Lock()
    barrier = threading.Barrier(20)

    def worker():
        barrier.wait()
        reservation = limiter.reserve("shared", 5, 60)
        if reservation is not None:
            with lock:
                granted.append(reservation)

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(granted) == 5


def test_window_change_applies_and_old_events_are_pruned():
    clock = ManualClock()
    limiter = RateLimiter(clock=clock, sweep_every=1000)
    assert limiter.reserve("k", 2, 60) is not None
    assert limiter.reserve("k", 2, 60) is not None
    clock.advance(30)
    assert limiter.reserve("k", 2, 10) is not None
    assert limiter.reserve("k", 2, 10) is not None
    assert limiter.reserve("k", 2, 10) is None
