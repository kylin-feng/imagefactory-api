import io

import pytest

from imagefactory.errors import AppError, ValidationError
from imagefactory.http import (
    Request,
    client_ip,
    header,
    is_json_content_type,
    json_response,
    parse_content_length,
    parse_json_object,
    read_body,
    split_target,
    text_response,
)


def test_split_target_decodes_query_and_normalises_path():
    path, query = split_target("/api/task/?id=abc%2Fdef&x=1&x=2&empty")
    assert path == "/api/task"
    assert query == {"id": "abc/def", "x": "1", "empty": ""}


def test_split_target_root_and_empty_path():
    assert split_target("/")[0] == "/"
    assert split_target("")[0] == "/"
    assert split_target("http://example.com/api/me")[0] == "/api/me"


def test_parse_content_length():
    assert parse_content_length(None, 100) == 0
    assert parse_content_length("", 100) == 0
    assert parse_content_length("12", 100) == 12
    with pytest.raises(ValidationError):
        parse_content_length("-1", 100)
    with pytest.raises(ValidationError):
        parse_content_length("abc", 100)
    with pytest.raises(AppError) as exc:
        parse_content_length("101", 100)
    assert exc.value.status == 413
    assert exc.value.code == "payload_too_large"


def test_read_body_requires_exact_length():
    assert read_body(io.BytesIO(b"abc"), 3) == b"abc"
    assert read_body(io.BytesIO(b""), 0) == b""
    with pytest.raises(ValidationError) as exc:
        read_body(io.BytesIO(b"a"), 2)
    assert exc.value.code == "incomplete_body"


def test_json_content_type():
    assert is_json_content_type("application/json") is True
    assert is_json_content_type("application/json; charset=utf-8") is True
    assert is_json_content_type("Application/JSON") is True
    assert is_json_content_type("text/plain") is False
    assert is_json_content_type(None) is False


def test_parse_json_object():
    assert parse_json_object(b"", None) == {}
    assert parse_json_object(b'{"a": 1}', "application/json") == {"a": 1}
    with pytest.raises(AppError) as exc:
        parse_json_object(b'{"a": 1}', "text/plain")
    assert exc.value.status == 415
    with pytest.raises(ValidationError):
        parse_json_object(b"{not-json}", "application/json")
    with pytest.raises(ValidationError):
        parse_json_object(b"[1,2]", "application/json")
    with pytest.raises(ValidationError):
        parse_json_object(b"\xff\xfe", "application/json")
    for bad in (b'{"x": Infinity}', b'{"x": -Infinity}', b'{"x": NaN}'):
        with pytest.raises(ValidationError):
            parse_json_object(bad, "application/json")


def test_header_is_case_insensitive():
    headers = {"content-type": "application/json", "X-ADMIN-SECRET": "s"}
    assert header(headers, "Content-Type") == "application/json"
    assert header(headers, "x-admin-secret") == "s"
    assert header(headers, "missing") is None


def test_client_ip_rejects_header_injection():
    headers = {"X-Forwarded-For": "203.0.113.7\nINFO forged"}
    assert client_ip(headers, "127.0.0.1", trust_proxy=True) == "127.0.0.1"


def test_client_ip_uses_last_forwarded_hop():
    spoofed = {"X-Forwarded-For": "1.2.3.4, 203.0.113.7"}
    assert client_ip(spoofed, "127.0.0.1", trust_proxy=True) == "203.0.113.7"
    assert client_ip({"X-Forwarded-For": "203.0.113.7"}, "peer", True) == "203.0.113.7"


def test_response_helpers():
    response = json_response(200, {"ok": True}, headers={"X-Test": "1"})
    assert response.status == 200
    assert response.headers["X-Test"] == "1"
    assert b'"ok":true' in response.body
    text = text_response(200, "hello")
    assert text.body == b"hello"
    assert text.content_type.startswith("text/plain")


def test_request_defaults():
    request = Request(method="GET", target="/", headers={}, body=b"")
    assert request.client_ip == "-"
    assert request.request_id == ""
    assert request.username == ""
