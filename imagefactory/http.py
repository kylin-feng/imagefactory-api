"""HTTP request parsing and response helpers (no sockets, easy to unit-test)."""
from __future__ import annotations

import json
import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Dict, Mapping, Optional, Tuple

from .errors import AppError, ValidationError

JSON_CONTENT_TYPE = "application/json"
_IP_RE = re.compile(r"^[0-9A-Za-z:.\[\]-]{1,64}$")


@dataclass
class Request:
    method: str
    target: str
    headers: Mapping[str, str]
    body: bytes
    client_ip: str = "-"
    request_id: str = ""
    username: str = ""


@dataclass
class Response:
    status: int
    body: bytes = b""
    content_type: str = "application/json; charset=utf-8"
    headers: Dict[str, str] = field(default_factory=dict)


def json_response(status: int, payload: dict, headers: Optional[dict] = None) -> Response:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return Response(
        status=status,
        body=body,
        content_type="application/json; charset=utf-8",
        headers=dict(headers or {}),
    )


def text_response(
    status: int, text: str, content_type: str = "text/plain; charset=utf-8"
) -> Response:
    return Response(status=status, body=text.encode("utf-8"), content_type=content_type)


def split_target(target: str) -> Tuple[str, Dict[str, str]]:
    """Return ``(normalised_path, first-value query params)``.

    URL-encoded values are decoded exactly once.  Repeated keys keep the first
    value, matching the previous ``dict(...)`` behaviour but without ambiguity.
    """
    parts = urllib.parse.urlsplit(target)
    path = parts.path or "/"
    if len(path) > 1:
        path = path.rstrip("/") or "/"
    query = {}
    for key, values in urllib.parse.parse_qs(
        parts.query, keep_blank_values=True, strict_parsing=False
    ).items():
        if values:
            query[key] = values[0]
    return path, query


def parse_content_length(value: Optional[str], max_bytes: int) -> int:
    if value is None or value == "":
        return 0
    try:
        length = int(value)
    except (TypeError, ValueError):
        raise ValidationError("Content-Length 非法", code="invalid_content_length")
    if length < 0:
        raise ValidationError("Content-Length 非法", code="invalid_content_length")
    if length > max_bytes:
        raise AppError(
            f"请求体不能超过 {max_bytes} 字节",
            code="payload_too_large",
            status=413,
        )
    return length


def read_body(stream, length: int) -> bytes:
    if length <= 0:
        return b""
    raw = stream.read(length)
    if len(raw) != length:
        raise ValidationError("请求体不完整", code="incomplete_body")
    return raw


def is_json_content_type(value: Optional[str]) -> bool:
    if not value:
        return False
    media_type = value.split(";", 1)[0].strip().lower()
    return media_type == JSON_CONTENT_TYPE


def _reject_json_constant(value: str):
    raise ValueError(f"non-finite JSON number: {value}")


def parse_json_object(raw: bytes, content_type: Optional[str]) -> dict:
    if not raw:
        return {}
    if not is_json_content_type(content_type):
        raise AppError(
            "Content-Type 必须是 application/json",
            code="unsupported_media_type",
            status=415,
        )
    try:
        data = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, ValueError):
        raise ValidationError("请求体不是合法的 JSON", code="invalid_json")
    if not isinstance(data, dict):
        raise ValidationError("请求体必须是 JSON 对象", code="invalid_json")
    return data


def header(headers: Mapping[str, str], name: str) -> Optional[str]:
    """Case-insensitive header lookup for plain dicts and email.Message."""
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return None


def client_ip(
    headers: Mapping[str, str], peer: str, trust_proxy: bool
) -> str:
    """Resolve the client IP.

    With ``TRUST_PROXY=1`` only the **last** ``X-Forwarded-For`` hop is used:
    a trusted reverse proxy appends the address it saw, while anything earlier
    in the header is client-controlled and must not be trusted for rate limits.
    """
    if trust_proxy:
        forwarded = header(headers, "X-Forwarded-For")
        if forwarded:
            candidate = forwarded.rsplit(",", 1)[-1].strip()
            if _IP_RE.match(candidate):
                return candidate
    return peer or "-"
