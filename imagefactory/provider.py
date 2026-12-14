"""DashScope image-synthesis client.

Only this module talks to the upstream provider.  It turns provider responses
into a small, stable contract (``PENDING`` / ``SUCCEEDED`` / ``FAILED``) and
never leaks raw provider error bodies to callers.
"""
from __future__ import annotations

import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Optional, Tuple

from .config import provider_host_allowed
from .errors import ProviderError
from .validation import (
    DEFAULT_IMAGE_HOST_SUFFIXES,
    is_allowed_image_url,
    validate_provider_task_id,
)

MAX_RESPONSE_BYTES = 1_048_576
MAX_ERROR_BODY_BYTES = 4096

_STATUS_SUCCEEDED = "SUCCEEDED"
_STATUS_FAILED = "FAILED"
_STATUS_PENDING = "PENDING"


class _RejectRedirect(urllib.request.HTTPRedirectHandler):
    """Never forward the Bearer key to a redirect target."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            "provider redirect rejected",
            headers,
            fp,
        )


def _parse_error_body(raw: bytes) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    try:
        data = json.loads(raw.decode("utf-8", errors="replace"))
    except (ValueError, TypeError):
        return None, None, None
    if not isinstance(data, dict):
        return None, None, None
    code = data.get("code")
    message = data.get("message")
    request_id = data.get("request_id")
    return (
        code if isinstance(code, str) else None,
        message if isinstance(message, str) else None,
        request_id if isinstance(request_id, str) else None,
    )


class DashScopeProvider:
    def __init__(
        self,
        api_key: str,
        create_url: str,
        query_url: str,
        model: str,
        *,
        timeout: int = 30,
        opener: Optional[Callable] = None,
        allowed_image_hosts=None,
        allowed_api_hosts=("dashscope.aliyuncs.com",),
    ) -> None:
        for name, url in (
            ("create_url", create_url),
            ("query_url", query_url),
        ):
            try:
                parts = urllib.parse.urlsplit(url)
                host = parts.hostname or ""
                port = parts.port
            except ValueError:
                raise ValueError(f"{name} must be a valid URL") from None
            if parts.scheme != "https":
                raise ValueError(f"{name} must use https://")
            if port not in (None, 443):
                raise ValueError(f"{name} must use the standard HTTPS port")
            if not provider_host_allowed(host, tuple(allowed_api_hosts)):
                raise ValueError(
                    f"{name} host {host!r} is not in the allowed provider hosts"
                )
        self._api_key = api_key
        self._create_url = create_url
        self._query_url = query_url if query_url.endswith("/") else query_url + "/"
        self._model = model
        self._timeout = timeout
        self._opener = opener or urllib.request.build_opener(_RejectRedirect()).open
        self._allowed_image_hosts = allowed_image_hosts

    @property
    def configured(self) -> bool:
        return bool(self._api_key)

    def _request_json(self, request: urllib.request.Request) -> dict:
        try:
            with self._opener(request, timeout=self._timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            body = b""
            try:
                body = exc.read(MAX_ERROR_BODY_BYTES)
            except Exception:  # pragma: no cover - best effort
                pass
            code, message, request_id = _parse_error_body(body)
            retryable = exc.code in (429, 500, 502, 503, 504)
            raise ProviderError(
                f"provider HTTP {exc.code}: {message or 'request failed'}",
                retryable=retryable,
                provider_code=code or f"http_{exc.code}",
                request_id=request_id,
            ) from None
        except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as exc:
            raise ProviderError(
                f"provider request failed: {exc}", retryable=True
            ) from None

        if len(raw) > MAX_RESPONSE_BYTES:
            raise ProviderError("provider response too large", retryable=False)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ProviderError("provider returned invalid JSON", retryable=False)
        if not isinstance(data, dict):
            raise ProviderError("provider returned unexpected payload", retryable=False)
        return data

    def create_task(self, prompt: str, size: str) -> str:
        if not self._api_key:
            raise ProviderError(
                "BAILIAN_API_KEY is not configured", retryable=False,
                provider_code="not_configured",
            )
        body = {
            "model": self._model,
            "input": {"prompt": prompt},
            "parameters": {"size": size, "n": 1},
        }
        request = urllib.request.Request(
            self._create_url,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
                "X-DashScope-Async": "enable",
            },
            method="POST",
        )
        data = self._request_json(request)
        output = data.get("output")
        task_id = output.get("task_id") if isinstance(output, dict) else None
        if not isinstance(task_id, str) or not task_id:
            raise ProviderError(
                "provider did not return a task id", retryable=False,
                provider_code="missing_task_id",
            )
        try:
            return validate_provider_task_id(task_id)
        except Exception:
            raise ProviderError(
                "provider returned an invalid task id", retryable=False,
                provider_code="invalid_task_id",
            ) from None

    def query_task(self, provider_task_id: str) -> Tuple[str, Optional[str], str]:
        if not self._api_key:
            raise ProviderError(
                "BAILIAN_API_KEY is not configured", retryable=False,
                provider_code="not_configured",
            )
        safe_id = urllib.parse.quote(provider_task_id, safe="")
        request = urllib.request.Request(
            f"{self._query_url}{safe_id}",
            headers={"Authorization": f"Bearer {self._api_key}"},
            method="GET",
        )
        data = self._request_json(request)
        output = data.get("output")
        if not isinstance(output, dict):
            raise ProviderError("provider returned no output", retryable=False)
        status = output.get("task_status")
        if status == _STATUS_SUCCEEDED:
            results = output.get("results")
            url = ""
            if isinstance(results, list) and results and isinstance(results[0], dict):
                candidate = results[0].get("url")
                if isinstance(candidate, str):
                    url = candidate
            if not url or not is_allowed_image_url(
                url,
                self._allowed_image_hosts or DEFAULT_IMAGE_HOST_SUFFIXES,
            ):
                raise ProviderError(
                    "provider returned an untrusted image URL", retryable=False,
                    provider_code="invalid_result_url",
                )
            return _STATUS_SUCCEEDED, url, ""
        if status in (_STATUS_FAILED, "CANCELED"):
            message = output.get("message") or output.get("code") or "生成失败"
            if not isinstance(message, str):
                message = "生成失败"
            return _STATUS_FAILED, None, message[:200]
        return _STATUS_PENDING, None, ""
