import pytest

from imagefactory.errors import ValidationError
from imagefactory.validation import (
    PROMPT_MAX,
    TEMPLATE_MAX,
    is_allowed_image_url,
    validate_activation_code,
    validate_admin_credits,
    validate_batch,
    validate_gallery_id,
    validate_gallery_prompt,
    validate_generate,
    validate_idempotency_key,
    validate_pagination,
    validate_task_id,
)

VALID_URL = "https://dashscope-result-sh.oss-cn-shanghai.aliyuncs.com/a/b.png?x=1"


def test_validate_generate_defaults_and_trimming():
    prompt, size, template = validate_generate("  a cat  ")
    assert prompt == "a cat"
    assert size == "1024*1024"
    assert template == ""


def test_validate_generate_accepts_whitelisted_size_and_template():
    prompt, size, template = validate_generate("cat", "720*1280", " photo ")
    assert (prompt, size, template) == ("cat", "720*1280", "photo")


@pytest.mark.parametrize("size", ["800*800", "1024x1024", "", "1024*1024*2"])
def test_validate_generate_rejects_non_whitelisted_size(size):
    with pytest.raises(ValidationError) as exc:
        validate_generate("cat", size)
    assert exc.value.code == "invalid_size"


def test_validate_generate_rejects_empty_and_long_prompt():
    with pytest.raises(ValidationError):
        validate_generate("   ")
    with pytest.raises(ValidationError):
        validate_generate("x" * (PROMPT_MAX + 1))


def test_validate_generate_rejects_non_string_fields():
    with pytest.raises(ValidationError):
        validate_generate(123)
    with pytest.raises(ValidationError):
        validate_generate("cat", 1024)


def test_validate_generate_rejects_long_template():
    with pytest.raises(ValidationError):
        validate_generate("cat", template="x" * (TEMPLATE_MAX + 1))


def test_validate_gallery_prompt_limit():
    assert validate_gallery_prompt("x" * 800) == "x" * 800
    with pytest.raises(ValidationError):
        validate_gallery_prompt("x" * 801)


def test_task_id_validation():
    assert validate_task_id("a" * 32) == "a" * 32
    for value in ("A" * 32, "a" * 31, "g" * 32, "../etc/passwd", ""):
        with pytest.raises(ValidationError):
            validate_task_id(value)


def test_idempotency_key_validation():
    assert validate_idempotency_key("") == ""
    assert validate_idempotency_key(" order:123 ") == "order:123"
    for value in ("has space", "with/slash", "x" * 65):
        with pytest.raises(ValidationError):
            validate_idempotency_key(value)


def test_activation_code_is_uppercased_and_checked():
    assert validate_activation_code(" abcd1234 ") == "ABCD1234"
    for value in ("abc", "code with space", "x" * 65, "ABC$123"):
        with pytest.raises(ValidationError):
            validate_activation_code(value)


def test_pagination_defaults_and_limits():
    assert validate_pagination() == (30, 0)
    assert validate_pagination("100", "5") == (100, 5)
    for limit in ("0", "101", "abc"):
        with pytest.raises(ValidationError):
            validate_pagination(limit)
    with pytest.raises(ValidationError):
        validate_pagination("10", "-1")


def test_gallery_id_and_admin_values():
    assert validate_gallery_id("7") == 7
    with pytest.raises(ValidationError):
        validate_gallery_id(0)
    with pytest.raises(ValidationError):
        validate_gallery_id("x")

    assert validate_batch(None) == 1
    assert validate_batch(50) == 50
    for value in (0, 51, "x", True, 1.9, float("inf")):
        with pytest.raises(ValidationError):
            validate_batch(value)
    assert validate_batch(2.0) == 2

    assert validate_admin_credits(None) == 30
    for value in (0, 10001, "x", False, 30.9):
        with pytest.raises(ValidationError):
            validate_admin_credits(value)


@pytest.mark.parametrize(
    "url",
    [
        VALID_URL,
        "https://x.aliyuncs.com/a.png",
        "https://foo.aliyun.com/a.png",
        "https://cdn.alicdn.com/a.png",
    ],
)
def test_allowed_image_urls(url):
    assert is_allowed_image_url(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "http://dashscope-result-sh.oss-cn-shanghai.aliyuncs.com/a.png",
        "https://evil.example/x.png",
        "https://aliyuncs.com.evil.example/x.png",
        "https://user:pass@x.aliyuncs.com/a.png",
        "https://x.aliyuncs.com:8443/a.png",
        "https://x.aliyuncs.com:bad/a.png",
        "https://x.aliyuncs.com:99999999/a.png",
        "https://127.0.0.1/a.png",
        "file:///etc/passwd",
        "",
        None,
        "https://x.aliyuncs.com/" + "a" * 3000,
    ],
)
def test_rejected_image_urls(url):
    assert is_allowed_image_url(url) is False
