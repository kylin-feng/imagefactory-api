from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from imagefactory import __version__  # noqa: F401 - imported by some tests
from imagefactory.api import Api, Services
from imagefactory.billing import AccountService, AdminService, CreditService
from imagefactory.http import Request
from imagefactory.ratelimit import RateLimiter
from imagefactory.security import TokenService

from .fakes import FakeProvider, FakeStore, ManualClock, make_config


class DateTimeClock:
    def __init__(self, value: datetime = None) -> None:
        self.value = value or datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value = self.value + timedelta(seconds=seconds)


class Harness:
    def __init__(
        self,
        config,
        store: FakeStore,
        provider: FakeProvider,
        date_clock: DateTimeClock,
        mono_clock: ManualClock,
        archiver=None,
    ) -> None:
        self.config = config
        self.store = store
        self.provider = provider
        self.date_clock = date_clock
        self.mono_clock = mono_clock
        self.tokens = TokenService(
            config.jwt_secret, config.jwt_ttl_seconds, clock=mono_clock
        )
        self.services = Services(
            config=config,
            store=store,
            tokens=self.tokens,
            accounts=AccountService(store, config.init_credits, clock=date_clock),
            credits=CreditService(store, config.gen_cost, clock=date_clock),
            admin=AdminService(store),
            provider=provider,
            limiter=RateLimiter(clock=mono_clock),
            archiver=archiver,
        )
        self.api = Api(self.services, clock=mono_clock)

    def token(self, username: str, token_version: int = 0) -> str:
        return self.tokens.issue(username, token_version)

    def request(
        self,
        method: str,
        path: str,
        payload=None,
        token: str = None,
        headers: dict = None,
        client_ip: str = "127.0.0.1",
    ):
        request_headers = {}
        body = b""
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        if token:
            request_headers["Authorization"] = f"Bearer {token}"
        if headers:
            request_headers.update(headers)
        return self.api.handle(
            Request(
                method=method,
                target=path,
                headers=request_headers,
                body=body,
                client_ip=client_ip,
                request_id="test-request",
            )
        )

    def json(self, response):
        return json.loads(response.body.decode("utf-8"))

    def get(self, path, **kwargs):
        return self.request("GET", path, **kwargs)

    def post(self, path, payload=None, **kwargs):
        return self.request("POST", path, payload=payload, **kwargs)

    def delete(self, path, **kwargs):
        return self.request("DELETE", path, **kwargs)


@pytest.fixture
def mono_clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def date_clock() -> DateTimeClock:
    return DateTimeClock()


@pytest.fixture
def config():
    return make_config()


@pytest.fixture
def store(date_clock) -> FakeStore:
    return FakeStore(clock=date_clock)


@pytest.fixture
def provider() -> FakeProvider:
    return FakeProvider()


@pytest.fixture
def harness(config, store, provider, date_clock, mono_clock) -> Harness:
    return Harness(config, store, provider, date_clock, mono_clock)


@pytest.fixture
def harness_factory(mono_clock):
    created = []

    def _make(**config_overrides):
        date_clock = DateTimeClock()
        store = FakeStore(clock=date_clock)
        provider = FakeProvider()
        cfg = make_config(**config_overrides)
        harness = Harness(cfg, store, provider, date_clock, mono_clock)
        created.append(harness)
        return harness

    return _make
