import pytest

from imagefactory.errors import AuthenticationError, ValidationError
from imagefactory.security import (
    MAX_PASSWORD_BYTES,
    TokenService,
    hash_password,
    secrets_match,
    validate_password,
    validate_username,
    verify_password,
)

from .fakes import ManualClock


def test_token_roundtrip_includes_subject_and_version():
    clock = ManualClock()
    service = TokenService("s" * 40, ttl_seconds=3600, clock=clock)
    token = service.issue("alice", token_version=3)
    principal = service.verify(token)
    assert principal.username == "alice"
    assert principal.token_version == 3


def test_expired_token_is_rejected():
    clock = ManualClock()
    service = TokenService("s" * 40, ttl_seconds=60, clock=clock)
    token = service.issue("alice")
    clock.advance(61)
    with pytest.raises(AuthenticationError) as exc:
        service.verify(token)
    assert exc.value.code == "token_expired"


def test_tampered_signature_is_rejected():
    service = TokenService("s" * 40, ttl_seconds=60, clock=ManualClock())
    token = service.issue("alice")
    header, payload, signature = token.split(".")
    tampered = f"{header}.{payload}.{signature[:-1]}A"
    with pytest.raises(AuthenticationError):
        service.verify(tampered)


def test_token_signed_with_another_secret_is_rejected():
    clock = ManualClock()
    other = TokenService("x" * 40, ttl_seconds=60, clock=clock)
    verifier = TokenService("s" * 40, ttl_seconds=60, clock=clock)
    with pytest.raises(AuthenticationError):
        verifier.verify(other.issue("alice"))


def test_alg_none_token_is_rejected():
    import base64
    import json

    def enc(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    token = f"{enc({'alg': 'none'})}.{enc({'sub': 'alice', 'iat': 1, 'exp': 9999999999})}."
    service = TokenService("s" * 40, ttl_seconds=60, clock=ManualClock())
    with pytest.raises(AuthenticationError):
        service.verify(token)


@pytest.mark.parametrize(
    "token",
    ["", "abc", "a.b", "a.b.c.d", "not-a-token", "." * 3, None, "a" * 5000],
)
def test_malformed_tokens_are_rejected(token):
    service = TokenService("s" * 40, ttl_seconds=60, clock=ManualClock())
    with pytest.raises(AuthenticationError):
        service.verify(token)


def test_password_length_boundary_is_measured_in_bytes():
    validate_password("a" * 6)
    validate_password("密码" * 12)  # 24 Chinese characters == 72 bytes
    with pytest.raises(ValidationError):
        validate_password("a" * 5)
    with pytest.raises(ValidationError):
        validate_password("a" * (MAX_PASSWORD_BYTES + 1))
    with pytest.raises(ValidationError):
        validate_password("密" * 25)  # 75 bytes


def test_password_with_nul_is_rejected():
    with pytest.raises(ValidationError):
        validate_password("abc\x00def")
    assert verify_password("abc\x00def", "$2b$12$" + "x" * 53) is False


def test_hash_and_verify_password():
    hashed = hash_password("correct horse", rounds=4)
    assert hashed.startswith("$2")
    assert verify_password("correct horse", hashed)
    assert not verify_password("wrong horse", hashed)


def test_verify_password_handles_malformed_hash():
    assert verify_password("secret", "not-a-bcrypt-hash") is False
    assert verify_password("", "not-a-bcrypt-hash") is False
    assert verify_password("secret", None) is False


def test_verify_password_rejects_overlong_input_without_raising():
    assert verify_password("a" * (MAX_PASSWORD_BYTES + 1), hash_password("okpass")) is False


@pytest.mark.parametrize("name", ["ab", "alice", "张三", "user.name", "a-b_c", "x" * 32])
def test_valid_usernames(name):
    assert validate_username(name) == name


@pytest.mark.parametrize("name", ["", "a", "x" * 33, "has space", "bad/slash", "line\nbreak", 42, None])
def test_invalid_usernames(name):
    with pytest.raises(ValidationError):
        validate_username(name)


def test_secrets_match_is_false_for_empty_values():
    assert secrets_match("same", "same") is True
    assert secrets_match("same", "different") is False
    assert secrets_match("", "") is False
    assert secrets_match(None, "x") is False
    assert secrets_match("x", "") is False
