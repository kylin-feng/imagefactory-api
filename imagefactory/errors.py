"""Typed application errors mapped to stable HTTP responses."""
from __future__ import annotations

from typing import Optional


class AppError(Exception):
    """An error that is safe to show to API clients."""

    status = 400
    code = "invalid_request"

    def __init__(
        self,
        message: str,
        *,
        code: Optional[str] = None,
        status: Optional[int] = None,
        headers: Optional[dict] = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if status is not None:
            self.status = status
        self.headers = headers or {}


class ValidationError(AppError):
    status = 400
    code = "invalid_request"


class AuthenticationError(AppError):
    status = 401
    code = "unauthorized"


class ForbiddenError(AppError):
    status = 403
    code = "forbidden"


class NotFoundError(AppError):
    status = 404
    code = "not_found"


class ConflictError(AppError):
    status = 409
    code = "conflict"


class DuplicateUser(ConflictError):
    code = "username_taken"

    def __init__(self) -> None:
        super().__init__("用户名已被占用")


class DuplicateTask(ConflictError):
    code = "duplicate_task"

    def __init__(self) -> None:
        super().__init__("任务已存在")


class DuplicateLedger(ConflictError):
    code = "duplicate_ledger"

    def __init__(self) -> None:
        super().__init__("积分流水重复")


class InsufficientCredits(AppError):
    status = 402
    code = "no_credits"


class RateLimited(AppError):
    status = 429
    code = "rate_limited"


class ProviderError(AppError):
    """The upstream image provider failed.

    ``detail`` is for logs only; clients receive :attr:`code` and a request id.
    """

    status = 502
    code = "provider_error"

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = True,
        provider_code: Optional[str] = None,
        request_id: Optional[str] = None,
    ) -> None:
        super().__init__(message, code="provider_error")
        self.retryable = retryable
        self.provider_code = provider_code
        self.request_id = request_id


class InternalError(AppError):
    status = 500
    code = "internal"


class SchemaError(RuntimeError):
    """Database schema is missing required tables or columns."""
