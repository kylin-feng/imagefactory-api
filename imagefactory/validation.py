"""Pure input validation helpers (no I/O, fully unit-testable)."""
from __future__ import annotations

import re
import urllib.parse
from typing import Any, Iterable, Tuple

from .errors import ValidationError

PROMPT_MAX = 800
TEMPLATE_MAX = 64
GALLERY_PROMPT_MAX = 800
DEFAULT_SIZE = "1024*1024"
ALLOWED_SIZES = ("1024*1024", "720*1280", "1280*720")

GALLERY_DEFAULT_LIMIT = 30
GALLERY_MAX_LIMIT = 100
GALLERY_MAX_OFFSET = 1_000_000

TASK_ID_RE = re.compile(r"^[0-9a-f]{32}$")
PROVIDER_TASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
CODE_RE = re.compile(r"^[A-Z0-9]{4,64}$")
IDEMPOTENCY_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")

DEFAULT_IMAGE_HOST_SUFFIXES = (
    ".aliyuncs.com",
    ".aliyun.com",
    ".alicdn.com",
)


def text(value: Any, field: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValidationError(f"{field} 必须是字符串", code="invalid_request")
    return value.strip()


def _int(value: Any, field: str) -> int:
    if isinstance(value, bool):
        raise ValidationError(f"{field} 必须是整数", code="invalid_request")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        try:
            if not value.is_integer():
                raise ValidationError(
                    f"{field} 必须是整数", code="invalid_request"
                )
            return int(value)
        except (OverflowError, ValueError):
            raise ValidationError(f"{field} 必须是整数", code="invalid_request")
    if isinstance(value, str):
        stripped = value.strip()
        if not re.fullmatch(r"-?\d{1,32}", stripped):
            raise ValidationError(f"{field} 必须是整数", code="invalid_request")
        return int(stripped)
    raise ValidationError(f"{field} 必须是整数", code="invalid_request")


def validate_generate(
    prompt: Any, size: Any = None, template: Any = None
) -> Tuple[str, str, str]:
    prompt_text = text(prompt, "prompt")
    if not prompt_text:
        raise ValidationError("请输入提示词", code="invalid_prompt")
    if len(prompt_text) > PROMPT_MAX:
        raise ValidationError(
            f"提示词太长（最多 {PROMPT_MAX} 字符）", code="invalid_prompt"
        )
    if size is None:
        size_text = DEFAULT_SIZE
    else:
        size_text = text(size, "size")
        if not size_text:
            raise ValidationError(
                "size 仅支持 " + ", ".join(ALLOWED_SIZES), code="invalid_size"
            )
    if size_text not in ALLOWED_SIZES:
        raise ValidationError(
            "size 仅支持 " + ", ".join(ALLOWED_SIZES), code="invalid_size"
        )
    template_text = text(template, "template")
    if len(template_text) > TEMPLATE_MAX:
        raise ValidationError(
            f"template 太长（最多 {TEMPLATE_MAX} 字符）", code="invalid_template"
        )
    return prompt_text, size_text, template_text


def validate_gallery_prompt(prompt: Any) -> str:
    prompt_text = text(prompt, "prompt")
    if len(prompt_text) > GALLERY_PROMPT_MAX:
        raise ValidationError(
            f"画廊提示词太长（最多 {GALLERY_PROMPT_MAX} 字符）",
            code="invalid_prompt",
        )
    return prompt_text


def validate_task_id(value: Any) -> str:
    task_id = text(value, "task_id")
    if not TASK_ID_RE.match(task_id):
        raise ValidationError("task_id 格式不正确", code="invalid_task_id")
    return task_id


def validate_provider_task_id(value: Any) -> str:
    provider_id = text(value, "provider_task_id")
    if not PROVIDER_TASK_ID_RE.match(provider_id):
        raise ValidationError("provider task_id 格式不正确", code="invalid_task_id")
    return provider_id


def validate_activation_code(value: Any) -> str:
    code = text(value, "code").upper()
    if not CODE_RE.match(code):
        raise ValidationError("激活码格式不正确", code="invalid_code")
    return code


def validate_idempotency_key(value: Any) -> str:
    key = text(value, "Idempotency-Key")
    if not key:
        return ""
    if not IDEMPOTENCY_RE.match(key):
        raise ValidationError(
            "Idempotency-Key 仅支持 1~64 位字母、数字和 _.:-",
            code="invalid_idempotency_key",
        )
    return key


def validate_pagination(limit: Any = None, offset: Any = None) -> Tuple[int, int]:
    limit_value = GALLERY_DEFAULT_LIMIT if limit in (None, "") else _int(limit, "limit")
    offset_value = 0 if offset in (None, "") else _int(offset, "offset")
    if not 1 <= limit_value <= GALLERY_MAX_LIMIT:
        raise ValidationError(
            f"limit 需在 1~{GALLERY_MAX_LIMIT} 之间", code="invalid_pagination"
        )
    if not 0 <= offset_value <= GALLERY_MAX_OFFSET:
        raise ValidationError(
            f"offset 需在 0~{GALLERY_MAX_OFFSET} 之间", code="invalid_pagination"
        )
    return limit_value, offset_value


def validate_gallery_id(value: Any) -> int:
    gallery_id = _int(value, "id")
    if gallery_id <= 0:
        raise ValidationError("id 必须是正整数", code="invalid_id")
    return gallery_id


def validate_batch(value: Any = None) -> int:
    batch = 1 if value is None else _int(value, "batch")
    if not 1 <= batch <= 50:
        raise ValidationError("batch 需在 1~50 之间", code="invalid_batch")
    return batch


def validate_admin_credits(value: Any = None) -> int:
    credits = 30 if value is None else _int(value, "credits")
    if not 1 <= credits <= 10000:
        raise ValidationError("credits 需在 1~10000 之间", code="invalid_credits")
    return credits


def is_allowed_image_url(
    url: str, allowed_suffixes: Iterable[str] = DEFAULT_IMAGE_HOST_SUFFIXES
) -> bool:
    """Only allow HTTPS URLs on known object-storage hosts.

    Used before the server downloads a provider image, which keeps the archiver
    from becoming an SSRF gadget.
    """
    if not isinstance(url, str) or not url or len(url) > 2048:
        return False
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if parts.scheme != "https":
        return False
    if parts.username or parts.password:
        return False
    try:
        port = parts.port
        host = (parts.hostname or "").lower()
    except ValueError:
        return False
    if port not in (None, 443):
        return False
    if not host or not any(host.endswith(suffix) for suffix in allowed_suffixes):
        return False
    return True
