import io
import json
import urllib.error
import urllib.request

import pytest

from imagefactory.errors import ProviderError
from imagefactory.provider import DashScopeProvider, _RejectRedirect

CREATE_URL = "https://dashscope.example/api/create"
QUERY_URL = "https://dashscope.example/api/tasks/"
VALID_URL = "https://dashscope-result-sh.oss-cn-shanghai.aliyuncs.com/a.png"


class FakeResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body
        self._read = False

    def read(self, size: int = -1) -> bytes:
        if self._read:
            return b""
        self._read = True
        if size is not None and size >= 0:
            return self._body[:size]
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeOpener:
    def __init__(self, response) -> None:
        self.response = response
        self.requests = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        if isinstance(self.response, BaseException):
            raise self.response
        return self.response


def make_provider(response, api_key="test-key"):
    opener = FakeOpener(response)
    provider = DashScopeProvider(
        api_key,
        CREATE_URL,
        QUERY_URL,
        "wanx-test",
        timeout=5,
        opener=opener,
        allowed_api_hosts=("dashscope.example",),
    )
    return provider, opener


def http_error(code: int, body: bytes) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        "https://dashscope.example/x", code, "error", {}, io.BytesIO(body)
    )


def test_provider_rejects_non_https_or_unlisted_hosts():
    with pytest.raises(ValueError):
        DashScopeProvider(
            "key",
            "http://dashscope.example/create",
            QUERY_URL,
            "m",
            allowed_api_hosts=("dashscope.example",),
        )
    with pytest.raises(ValueError):
        DashScopeProvider(
            "key",
            CREATE_URL,
            "https://evil.example/tasks/",
            "m",
            allowed_api_hosts=("dashscope.example",),
        )


def test_provider_redirect_handler_refuses_to_forward_credentials():
    handler = _RejectRedirect()
    request = urllib.request.Request(
        CREATE_URL, headers={"Authorization": "Bearer secret"}
    )
    with pytest.raises(urllib.error.HTTPError):
        handler.redirect_request(
            request,
            io.BytesIO(b""),
            302,
            "Found",
            {},
            "https://evil.example/steal",
        )


def test_create_task_sends_expected_request():
    provider, opener = make_provider(
        FakeResponse(b'{"output": {"task_id": "abc-123"}}')
    )
    assert provider.create_task("a cat", "1024*1024") == "abc-123"
    request = opener.requests[0]
    assert request.full_url == CREATE_URL
    assert request.get_method() == "POST"
    assert request.get_header("Authorization") == "Bearer test-key"
    assert request.get_header("X-dashscope-async") == "enable"
    body = json.loads(request.data.decode())
    assert body["model"] == "wanx-test"
    assert body["input"] == {"prompt": "a cat"}
    assert body["parameters"] == {"size": "1024*1024", "n": 1}


def test_create_task_missing_task_id():
    provider, _ = make_provider(FakeResponse(b'{"output": {}}'))
    with pytest.raises(ProviderError) as exc:
        provider.create_task("a cat", "1024*1024")
    assert exc.value.provider_code == "missing_task_id"


def test_create_task_invalid_task_id():
    provider, _ = make_provider(
        FakeResponse(b'{"output": {"task_id": "../../etc/passwd"}}')
    )
    with pytest.raises(ProviderError) as exc:
        provider.create_task("a cat", "1024*1024")
    assert exc.value.provider_code == "invalid_task_id"


def test_query_success():
    provider, opener = make_provider(
        FakeResponse(
            json.dumps(
                {"output": {"task_status": "SUCCEEDED", "results": [{"url": VALID_URL}]}}
            ).encode()
        )
    )
    status, url, message = provider.query_task("abc-123")
    assert status == "SUCCEEDED"
    assert url == VALID_URL
    assert message == ""
    assert opener.requests[0].full_url == QUERY_URL + "abc-123"


def test_query_quotes_task_id():
    provider, opener = make_provider(
        FakeResponse(b'{"output": {"task_status": "PENDING"}}')
    )
    provider.query_task("a/b?c=d")
    assert opener.requests[0].full_url == QUERY_URL + "a%2Fb%3Fc%3Dd"


@pytest.mark.parametrize("status", ["FAILED", "CANCELED"])
def test_query_failure_statuses(status):
    provider, _ = make_provider(
        FakeResponse(
            json.dumps(
                {"output": {"task_status": status, "message": "boom"}}
            ).encode()
        )
    )
    state, url, message = provider.query_task("abc")
    assert state == "FAILED"
    assert url is None
    assert message == "boom"


def test_query_pending_and_unknown_are_pending():
    for status in ("PENDING", "RUNNING", "SOMETHING_NEW"):
        provider, _ = make_provider(
            FakeResponse(
                json.dumps({"output": {"task_status": status}}).encode()
            )
        )
        assert provider.query_task("abc")[0] == "PENDING"


def test_query_rejects_untrusted_result_url():
    for url in ("https://evil.example/a.png", "http://x.aliyuncs.com/a.png"):
        provider, _ = make_provider(
            FakeResponse(
                json.dumps(
                    {"output": {"task_status": "SUCCEEDED", "results": [{"url": url}]}}
                ).encode()
            )
        )
        with pytest.raises(ProviderError) as exc:
            provider.query_task("abc")
        assert exc.value.provider_code == "invalid_result_url"


def test_query_without_results_is_provider_error():
    provider, _ = make_provider(
        FakeResponse(json.dumps({"output": {"task_status": "SUCCEEDED"}}).encode())
    )
    with pytest.raises(ProviderError):
        provider.query_task("abc")


def test_http_error_is_mapped_without_leaking_body():
    body = json.dumps(
        {"code": "InvalidApiKey", "message": "bad key", "request_id": "rid-1"}
    ).encode()
    provider, _ = make_provider(http_error(401, body))
    with pytest.raises(ProviderError) as exc:
        provider.query_task("abc")
    assert exc.value.provider_code == "InvalidApiKey"
    assert exc.value.request_id == "rid-1"
    assert exc.value.retryable is False
    assert "bad key" in str(exc.value)


@pytest.mark.parametrize("code,retryable", [(429, True), (500, True), (503, True), (400, False)])
def test_http_error_retryability(code, retryable):
    provider, _ = make_provider(http_error(code, b"{}"))
    with pytest.raises(ProviderError) as exc:
        provider.create_task("cat", "1024*1024")
    assert exc.value.retryable is retryable


def test_network_error_is_retryable():
    provider, _ = make_provider(urllib.error.URLError("connection refused"))
    with pytest.raises(ProviderError) as exc:
        provider.query_task("abc")
    assert exc.value.retryable is True


def test_oversized_response_is_rejected():
    huge = b"{" + b" " * (1024 * 1024 + 10) + b"}"
    provider, _ = make_provider(FakeResponse(huge))
    with pytest.raises(ProviderError) as exc:
        provider.query_task("abc")
    assert "too large" in str(exc.value)


def test_invalid_json_is_rejected():
    provider, _ = make_provider(FakeResponse(b"not json"))
    with pytest.raises(ProviderError) as exc:
        provider.query_task("abc")
    assert "invalid JSON" in str(exc.value)


def test_unconfigured_provider_fails_without_network():
    opener = FakeOpener(FakeResponse(b"{}"))
    provider = DashScopeProvider(
        "",
        CREATE_URL,
        QUERY_URL,
        "m",
        opener=opener,
        allowed_api_hosts=("dashscope.example",),
    )
    with pytest.raises(ProviderError) as exc:
        provider.create_task("cat", "1024*1024")
    assert exc.value.provider_code == "not_configured"
    with pytest.raises(ProviderError):
        provider.query_task("abc")
    assert opener.requests == []
