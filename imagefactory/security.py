"""Token and password primitives.

The access token is a standard HS256 JWT (``alg``/``typ`` header, ``sub``,
``iat``, ``exp`` and ``tv`` claims) implemented with the standard library so the
service has no crypto dependency beyond bcrypt.  Verification is fail-closed:
only ``HS256`` is accepted, the signature is checked in constant time before the
payload is parsed, and expiry is always enforced.

``tv`` is the user's ``token_version``; rotating it in the database revokes every
token issued for that user.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass
from typing import Callable, Optional

from .errors import AuthenticationError, ValidationError

_HEADER = {"alg": "HS256", "typ": "JWT"}
_B64_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_USERNAME_RE = re.compile(r"^[\w.-]{2,32}$", re.UNICODE)

MIN_PASSWORD_BYTES = 6
MAX_PASSWORD_BYTES = 72
MAX_TOKEN_LENGTH = 4096
CLOCK_SKEW_SECONDS = 300


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(segment: str) -> bytes:
    if not segment or not _B64_RE.match(segment):
        raise ValueError("invalid base64url segment")
    padded = segment + "=" * (-len(segment) % 4)
    try:
        return base64.b64decode(padded, altchars=b"-_", validate=True)
    except (binascii.Error, ValueError) as exc:  # pragma: no cover - defensive
        raise ValueError("invalid base64url segment") from exc


@dataclass(frozen=True)
class Principal:
    username: str
    token_version: int = 0


class TokenService:
    def __init__(
        self,
        secret: str,
        ttl_seconds: int = 86400,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not secret:
            raise ValueError("JWT secret must not be empty")
        if ttl_seconds <= 0:
            raise ValueError("token TTL must be positive")
        self._secret = secret.encode("utf-8")
        self.ttl_seconds = int(ttl_seconds)
        self._clock = clock

    def issue(self, username: str, token_version: int = 0) -> str:
        if not username:
            raise ValueError("username must not be empty")
        now = int(self._clock())
        header = _b64encode(
            json.dumps(_HEADER, separators=(",", ":"), sort_keys=True).encode()
        )
        payload = _b64encode(
            json.dumps(
                {
                    "sub": username,
                    "iat": now,
                    "exp": now + self.ttl_seconds,
                    "tv": int(token_version),
                },
                separators=(",", ":"),
                sort_keys=True,
            ).encode()
        )
        signing_input = f"{header}.{payload}"
        signature = _b64encode(
            hmac.new(self._secret, signing_input.encode(), hashlib.sha256).digest()
        )
        return f"{signing_input}.{signature}"

    def verify(self, token: str) -> Principal:
        if not token or not isinstance(token, str) or len(token) > MAX_TOKEN_LENGTH:
            raise AuthenticationError("无效的登录凭证", code="invalid_token")
        parts = token.split(".")
        if len(parts) != 3:
            raise AuthenticationError("无效的登录凭证", code="invalid_token")
        header_b64, payload_b64, signature = parts

        try:
            header = json.loads(_b64decode(header_b64))
        except (ValueError, TypeError):
            raise AuthenticationError("无效的登录凭证", code="invalid_token")
        if not isinstance(header, dict) or header.get("alg") != "HS256":
            raise AuthenticationError("无效的登录凭证", code="invalid_token")
        if header.get("typ") not in (None, "JWT"):
            raise AuthenticationError("无效的登录凭证", code="invalid_token")

        expected = _b64encode(
            hmac.new(
                self._secret,
                f"{header_b64}.{payload_b64}".encode(),
                hashlib.sha256,
            ).digest()
        )
        if not hmac.compare_digest(signature, expected):
            raise AuthenticationError("无效的登录凭证", code="invalid_token")

        try:
            payload = json.loads(_b64decode(payload_b64))
        except (ValueError, TypeError):
            raise AuthenticationError("无效的登录凭证", code="invalid_token")
        if not isinstance(payload, dict):
            raise AuthenticationError("无效的登录凭证", code="invalid_token")

        subject = payload.get("sub")
        exp = payload.get("exp")
        iat = payload.get("iat")
        tv = payload.get("tv", 0)
        if not isinstance(subject, str) or not subject:
            raise AuthenticationError("无效的登录凭证", code="invalid_token")
        if not isinstance(exp, int) or not isinstance(iat, int):
            raise AuthenticationError("无效的登录凭证", code="invalid_token")
        if not isinstance(tv, int) or tv < 0:
            raise AuthenticationError("无效的登录凭证", code="invalid_token")

        now = int(self._clock())
        if now >= exp:
            raise AuthenticationError("登录已过期，请重新登录", code="token_expired")
        if iat > now + CLOCK_SKEW_SECONDS:
            raise AuthenticationError("无效的登录凭证", code="invalid_token")
        return Principal(username=subject, token_version=tv)


def validate_username(username: str) -> str:
    if not isinstance(username, str):
        raise ValidationError(
            "用户名需为 2~32 位，仅限字母、数字、汉字、下划线、点和连字符",
            code="invalid_username",
        )
    value = username.strip()
    if not _USERNAME_RE.match(value):
        raise ValidationError(
            "用户名需为 2~32 位，仅限字母、数字、汉字、下划线、点和连字符",
            code="invalid_username",
        )
    return value


def validate_password(password: str) -> str:
    """Validate a password without silently truncating it.

    bcrypt (>=5) refuses inputs longer than 72 bytes; counting bytes also means
    30 Chinese characters exceed the limit even though they are only 30 chars.
    """
    if not isinstance(password, str) or not password:
        raise ValidationError("密码不能为空", code="invalid_password")
    if "\x00" in password:
        raise ValidationError("密码不能包含空字符", code="invalid_password")
    encoded = password.encode("utf-8")
    if len(encoded) < MIN_PASSWORD_BYTES:
        raise ValidationError("密码至少 6 位", code="invalid_password")
    if len(encoded) > MAX_PASSWORD_BYTES:
        raise ValidationError(
            "密码过长（最多 72 字节，约 24 个汉字）", code="invalid_password"
        )
    return password


def hash_password(password: str, *, rounds: int = 12) -> str:
    import bcrypt

    validate_password(password)
    try:
        return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds)).decode(
            "ascii"
        )
    except ValueError as exc:
        raise ValidationError("密码不符合要求", code="invalid_password") from exc


def verify_password(password: str, password_hash: Optional[str]) -> bool:
    import bcrypt

    if not password or not password_hash:
        return False
    encoded = password.encode("utf-8")
    if len(encoded) > MAX_PASSWORD_BYTES or "\x00" in password:
        return False
    try:
        return bcrypt.checkpw(encoded, password_hash.encode("utf-8"))
    except (ValueError, TypeError):
        return False


def secrets_match(provided: Optional[str], expected: str) -> bool:
    """Constant-time comparison for admin secrets and similar checks."""
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))
