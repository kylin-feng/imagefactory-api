import threading
from datetime import datetime, timezone

import pymysql
import pytest

from imagefactory.config import Config
from imagefactory.errors import SchemaError
from imagefactory.server import build_services, start_sweeper, wait_for_database

from .fakes import FakeStore, make_config


def test_build_services_wires_dependencies():
    store = FakeStore(clock=lambda: datetime.now(timezone.utc))
    services = build_services(make_config(), store=store)
    assert services.store is store
    assert services.tokens.ttl_seconds == 86400
    assert services.accounts.initial_credits == 10
    assert services.credits.gen_cost == 3
    assert services.archiver is None


def test_build_services_creates_archiver_when_configured(tmp_path):
    config = make_config(
        image_archive_dir=str(tmp_path / "images"),
        public_base_url="https://img.example.com",
    )
    services = build_services(config, store=FakeStore())
    assert services.archiver is not None
    assert (tmp_path / "images").is_dir()


def test_start_sweeper_stops_promptly():
    config = make_config(sweep_interval_seconds=3600)
    services = build_services(config, store=FakeStore())
    stop = threading.Event()
    thread = start_sweeper(services, stop)
    assert thread.daemon is True
    stop.set()
    thread.join(timeout=2)
    assert not thread.is_alive()


class FlakyStore:
    def __init__(self, failures: int, schema_error: bool = False) -> None:
        self.failures = failures
        self.schema_error = schema_error
        self.attempts = 0
        self.schema_calls = 0

    def ping(self):
        self.attempts += 1
        if self.attempts <= self.failures:
            raise pymysql.err.OperationalError(2003, "can't connect")
        return True

    def ensure_schema(self):
        self.schema_calls += 1
        if self.schema_error:
            raise SchemaError("missing table")


def _db_config():
    return Config(db_connect_retries=3, db_retry_delay=0)


def test_wait_for_database_retries_transient_failures():
    store = FlakyStore(failures=2)
    wait_for_database(store, _db_config())
    assert store.attempts == 3
    assert store.schema_calls == 1


def test_wait_for_database_gives_up_after_retries():
    store = FlakyStore(failures=10)
    with pytest.raises(RuntimeError):
        wait_for_database(store, _db_config())
    assert store.attempts == 3


def test_wait_for_database_does_not_retry_schema_errors():
    store = FlakyStore(failures=0, schema_error=True)
    with pytest.raises(SchemaError):
        wait_for_database(store, _db_config())
    assert store.schema_calls == 1
