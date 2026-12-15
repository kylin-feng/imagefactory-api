"""HTTP-independent API router.

``Api.handle()`` takes a parsed :class:`~imagefactory.http.Request` and returns a
:class:`~imagefactory.http.Response`.  It knows nothing about sockets, which
makes status codes, auth rules, validation and billing behaviour testable with
in-memory fakes.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Optional

from . import __version__
from .archive import ArchiveError, ImageArchiver
from .billing import AccountService, AdminService, CreditService
from .config import Config
from .errors import (
    AppError,
    AuthenticationError,
    ForbiddenError,
    NotFoundError,
    ProviderError,
    RateLimited,
)
from .http import (
    Request,
    Response,
    header,
    json_response,
    parse_json_object,
    split_target,
    text_response,
)
from .models import (
    TASK_CHARGED,
    TASK_REFUNDED,
    TASK_SUCCEEDED,
    isoformat_utc,
)
from .ports import Provider, Store
from .ratelimit import RateLimiter, Reservation
from .security import (
    TokenService,
    secrets_match,
    validate_password,
    validate_username,
)
from .validation import (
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

logger = logging.getLogger(__name__)

LOGIN_IP_LIMIT = 20
IDEMPOTENCY_LOCK_LIMIT = 1024


class _KeyedLockPool:
    """Bounded registry of per-key locks with reference-counted cleanup.

    Only requests that are currently holding or waiting for a key keep an
    entry, so the map cannot grow with the number of distinct idempotency
    keys.  At capacity the caller falls back to one shared lock: correctness
    is unchanged and the fallback only appears under pathological concurrency.
    """

    def __init__(self, max_entries: int = IDEMPOTENCY_LOCK_LIMIT) -> None:
        self._max_entries = max_entries
        self._state = threading.Lock()
        self._entries = {}
        self._overflow = threading.Lock()

    @contextmanager
    def hold(self, key):
        lock = None
        with self._state:
            entry = self._entries.get(key)
            if entry is not None:
                entry[1] += 1
                lock = entry[0]
            elif len(self._entries) < self._max_entries:
                lock = threading.Lock()
                self._entries[key] = [lock, 1]
        if lock is None:
            with self._overflow:
                yield
            return
        try:
            with lock:
                yield
        finally:
            with self._state:
                entry = self._entries.get(key)
                if entry is not None and entry[0] is lock:
                    entry[1] -= 1
                    if entry[1] == 0:
                        del self._entries[key]


@dataclass
class Services:
    config: Config
    store: Store
    tokens: TokenService
    accounts: AccountService
    credits: CreditService
    admin: AdminService
    provider: Provider
    limiter: RateLimiter
    archiver: Optional[ImageArchiver] = None


class Api:
    def __init__(self, services: Services, clock=time.monotonic) -> None:
        self.s = services
        self._clock = clock
        # Serialises the check-then-charge window for requests carrying the
        # same Idempotency-Key for the same user inside this process.  Locks
        # are per (username, key) so unrelated users never wait on each other;
        # the database unique key is the cross-process backstop.
        self._keyed_generate_locks = _KeyedLockPool()

    @contextmanager
    def _keyed_generate_guard(self, username: str, idempotency_key: str):
        if not idempotency_key:
            yield
            return
        with self._keyed_generate_locks.hold((username, idempotency_key)):
            yield

    # ── entry point ──────────────────────────────────────────────────────────
    def handle(self, request: Request) -> Response:
        path = "/"
        try:
            path, query = split_target(request.target)
        except ValueError:
            # urlsplit() rejects malformed IPv6 literals with ValueError;
            # that is a client error, not a 500.
            logger.info(
                "invalid request target request_id=%s", request.request_id
            )
            response = json_response(
                400, {"error": "请求路径不合法", "code": "invalid_request"}
            )
        else:
            try:
                response = self._dispatch(request, path, query)
            except AppError as exc:
                if exc.status >= 500:
                    logger.error(
                        "request failed request_id=%s path=%s code=%s error=%s",
                        request.request_id,
                        path,
                        exc.code,
                        exc,
                    )
                response = json_response(
                    exc.status,
                    {"error": exc.message, "code": exc.code},
                    headers=exc.headers,
                )
            except Exception:
                logger.exception(
                    "unhandled error request_id=%s path=%s", request.request_id, path
                )
                response = json_response(
                    500, {"error": "服务内部错误", "code": "internal"}
                )

        response.headers.setdefault("X-Request-Id", request.request_id or uuid.uuid4().hex)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        if path.startswith("/api") or path == "/":
            response.headers.setdefault("Cache-Control", "no-store")
        if not path.startswith("/api/admin"):
            self._apply_cors(request, response)
        return response

    def _apply_cors(self, request: Request, response: Response) -> None:
        origin = header(request.headers, "Origin")
        allowed = self.s.config.allowed_origins
        if not origin or not allowed:
            return
        if self.s.config.cors_allow_all or origin in allowed:
            response.headers["Access-Control-Allow-Origin"] = (
                "*" if self.s.config.cors_allow_all else origin
            )
            if not self.s.config.cors_allow_all:
                response.headers["Vary"] = "Origin"

    # ── dispatch ─────────────────────────────────────────────────────────────
    def _dispatch(self, request: Request, path: str, query: dict) -> Response:
        method = request.method.upper()
        if method == "OPTIONS":
            return self._options()
        if method == "GET":
            if path == "/":
                return text_response(200, "imagefactory-api ok")
            if path == "/api/health":
                return self._health()
            if path == "/api/me":
                return self._me(request)
            if path == "/api/task":
                return self._task(request, query)
            if path == "/api/gallery":
                return self._gallery(request, query)
            if path.startswith("/images/"):
                return self._image(path)
        if method == "POST":
            if path == "/api/register":
                return self._register(request)
            if path == "/api/login":
                return self._login(request)
            if path == "/api/redeem":
                return self._redeem(request)
            if path == "/api/generate":
                return self._generate(request)
            if path == "/api/save-gallery":
                return self._save_gallery(request)
            if path == "/api/admin/create-code":
                return self._admin_create_code(request)
        if method == "DELETE" and path == "/api/gallery":
            return self._delete_gallery(request, query)
        raise NotFoundError("接口不存在", code="not_found")

    def _options(self) -> Response:
        return Response(
            status=204,
            headers={
                "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
                "Access-Control-Allow-Headers": "Authorization, Content-Type, "
                "Idempotency-Key, X-Admin-Secret",
                "Access-Control-Max-Age": "600",
            },
        )

    # ── helpers ──────────────────────────────────────────────────────────────
    def _json(self, request: Request) -> dict:
        return parse_json_object(
            request.body, header(request.headers, "Content-Type")
        )

    def _authenticate(self, request: Request):
        auth = header(request.headers, "Authorization") or ""
        scheme, _, token = auth.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise AuthenticationError(
                "请先登录",
                code="unauthorized",
                headers={"WWW-Authenticate": "Bearer"},
            )
        principal = self.s.tokens.verify(token.strip())
        user = self.s.store.get_user(principal.username)
        if user is None:
            raise AuthenticationError("用户不存在", code="user_not_found")
        if user.token_version != principal.token_version:
            raise AuthenticationError(
                "登录已失效，请重新登录", code="token_revoked"
            )
        request.username = user.username
        return user

    def _optional_user(self, request: Request):
        auth = header(request.headers, "Authorization") or ""
        if not auth:
            return None
        return self._authenticate(request)

    def _reserve(self, key: str, limit: int, window: int, message: str) -> Reservation:
        reservation = self.s.limiter.reserve(key, limit, window)
        if reservation is None:
            retry = self.s.limiter.retry_after(key, window)
            raise RateLimited(
                message,
                headers={"Retry-After": str(max(1, retry))},
            )
        return reservation

    @staticmethod
    def _generation_payload(task, balance: int, idempotent: bool = False) -> dict:
        status = {
            TASK_CHARGED: "pending",
            TASK_SUCCEEDED: "done",
            TASK_REFUNDED: "failed",
        }.get(task.status, task.status)
        payload = {
            "task_id": task.task_id,
            "credits": balance,
            "prompt": task.prompt,
            "template": task.template,
            "status": status,
        }
        if idempotent:
            payload["idempotent"] = True
        return payload

    @staticmethod
    def _public_item(item, include_username: bool) -> dict:
        payload = {
            "id": item.id,
            "prompt": item.prompt,
            "image_url": item.image_url,
            "template": item.template,
            "created_at": isoformat_utc(item.created_at),
        }
        if include_username:
            payload["username"] = item.username
        return payload

    # ── GET endpoints ────────────────────────────────────────────────────────
    def _health(self) -> Response:
        try:
            ok = self.s.store.ping()
        except Exception:
            logger.exception("health check failed")
            ok = False
        if not ok:
            return json_response(
                503, {"status": "degraded", "code": "db_unavailable"}
            )
        return json_response(200, {"status": "ok", "version": __version__})

    def _me(self, request: Request) -> Response:
        user = self._authenticate(request)
        return json_response(
            200, {"username": user.username, "credits": user.credits}
        )

    def _task(self, request: Request, query: dict) -> Response:
        user = self._authenticate(request)
        task_id = validate_task_id(query.get("id"))
        self._reserve(
            f"poll:{user.username}",
            self.s.config.poll_limit_per_minute,
            60,
            "查询太频繁，请稍后再试",
        )
        task = self.s.credits.get_task_for_user(task_id, user.username)

        if task.status == TASK_REFUNDED:
            return json_response(
                200,
                {
                    "status": "failed",
                    "task_id": task.task_id,
                    "error": self._refund_message(task.failure_reason),
                    "refunded": True,
                },
            )
        if task.status == TASK_SUCCEEDED:
            return json_response(
                200,
                {
                    "status": "done",
                    "url": task.image_url or "",
                    "task_id": task.task_id,
                },
            )
        if not task.provider_task_id:
            return json_response(200, {"status": "pending", "task_id": task.task_id})

        try:
            provider_status, image_url, failure = self.s.provider.query_task(
                task.provider_task_id
            )
        except ProviderError as exc:
            logger.warning(
                "provider poll failed task=%s code=%s retryable=%s request=%s",
                task.task_id,
                exc.provider_code,
                exc.retryable,
                exc.request_id,
            )
            raise ProviderError(
                "图片服务暂时不可用，请稍后重试", retryable=exc.retryable
            )

        if provider_status == "SUCCEEDED" and image_url:
            final_url = image_url
            if self.s.archiver is not None:
                try:
                    final_url = self.s.archiver.archive(image_url)
                except ArchiveError as exc:
                    logger.warning(
                        "image archive skipped task=%s error=%s", task.task_id, exc
                    )
                except Exception:
                    logger.exception("image archive failed task=%s", task.task_id)
            self.s.credits.mark_succeeded(task.task_id, final_url)
            fresh = self.s.credits.get_task_for_user(task.task_id, user.username)
            if fresh.status == TASK_REFUNDED:
                return json_response(
                    200,
                    {
                        "status": "failed",
                        "task_id": task.task_id,
                        "error": self._refund_message(fresh.failure_reason),
                        "refunded": True,
                    },
                )
            return json_response(
                200,
                {
                    "status": "done",
                    "url": fresh.image_url or final_url,
                    "task_id": task.task_id,
                },
            )

        if provider_status == "FAILED":
            logger.info(
                "provider task failed task=%s reason=%s", task.task_id, failure
            )
            self.s.credits.refund(task.task_id, "provider_failed")
            return json_response(
                200,
                {
                    "status": "failed",
                    "task_id": task.task_id,
                    "error": "生成失败，积分已退回",
                    "refunded": True,
                },
            )

        return json_response(200, {"status": "pending", "task_id": task.task_id})

    @staticmethod
    def _refund_message(reason: Optional[str]) -> str:
        if reason == "timeout":
            return "任务超时，积分已退回"
        if reason == "provider_failed":
            return "生成失败，积分已退回"
        return "任务已取消，积分已退回"

    def _gallery(self, request: Request, query: dict) -> Response:
        mine = query.get("mine") == "1"
        limit, offset = validate_pagination(query.get("limit"), query.get("offset"))
        if mine:
            user = self._authenticate(request)
            items = self.s.store.list_gallery(limit, offset, user.username)
            return json_response(
                200,
                {"items": [self._public_item(item, True) for item in items]},
            )
        if not self.s.config.public_gallery:
            raise ForbiddenError("公开画廊未开启", code="gallery_disabled")
        items = self.s.store.list_gallery(limit, offset, None)
        return json_response(
            200, {"items": [self._public_item(item, False) for item in items]}
        )

    def _image(self, path: str) -> Response:
        if self.s.archiver is None:
            raise NotFoundError("图片不存在", code="not_found")
        name = path[len("/images/") :]
        found = self.s.archiver.read(name)
        if found is None:
            raise NotFoundError("图片不存在", code="not_found")
        body, content_type = found
        return Response(
            status=200,
            body=body,
            content_type=content_type,
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )

    # ── POST endpoints ───────────────────────────────────────────────────────
    def _register(self, request: Request) -> Response:
        self._reserve(
            f"register:{request.client_ip}",
            self.s.config.register_limit_per_hour,
            3600,
            "注册太频繁，请稍后再试",
        )
        data = self._json(request)
        username = validate_username(data.get("username") or "")
        password = validate_password(data.get("password") or "")
        user = self.s.accounts.register(username, password)
        token = self.s.tokens.issue(user.username, user.token_version)
        return json_response(
            200,
            {
                "token": token,
                "username": user.username,
                "credits": user.credits,
            },
        )

    def _login(self, request: Request) -> Response:
        data = self._json(request)
        username_raw = data.get("username")
        password = data.get("password")
        if not isinstance(username_raw, str) or not isinstance(password, str):
            raise AuthenticationError("用户名或密码错误", code="invalid_credentials")
        if not username_raw.strip() or len(username_raw) > 64 or len(password) > 1024:
            raise AuthenticationError("用户名或密码错误", code="invalid_credentials")
        username = username_raw.strip()
        account_key = f"login:{request.client_ip}:{username.lower()}"
        ip_key = f"login-ip:{request.client_ip}"
        account_reservation = self._reserve(
            account_key,
            self.s.config.login_max_failures,
            self.s.config.login_window_seconds,
            "登录尝试过于频繁，请稍后再试",
        )
        try:
            ip_reservation = self._reserve(
                ip_key,
                LOGIN_IP_LIMIT,
                self.s.config.login_window_seconds,
                "登录尝试过于频繁，请稍后再试",
            )
        except RateLimited:
            self.s.limiter.release(account_reservation)
            raise
        user = self.s.accounts.authenticate(username, password)
        if user is None:
            raise AuthenticationError("用户名或密码错误", code="invalid_credentials")
        self.s.limiter.reset(account_key)
        self.s.limiter.release(ip_reservation)
        self.s.limiter.release(account_reservation)
        token = self.s.tokens.issue(user.username, user.token_version)
        return json_response(
            200,
            {"token": token, "username": user.username, "credits": user.credits},
        )

    def _redeem(self, request: Request) -> Response:
        user = self._authenticate(request)
        self._reserve(
            f"redeem:{user.username}",
            self.s.config.redeem_limit_per_hour,
            3600,
            "兑换太频繁，请稍后再试",
        )
        data = self._json(request)
        code = validate_activation_code(data.get("code") or "")
        result = self.s.credits.redeem(user.username, code)
        status = 200 if result.ok else 400
        return json_response(
            status,
            {
                "ok": result.ok,
                "message": result.message,
                "reason": result.reason,
                "credits": result.balance,
            },
        )

    def _generate(self, request: Request) -> Response:
        user = self._authenticate(request)
        data = self._json(request)
        prompt, size, template = validate_generate(
            data.get("prompt"), data.get("size"), data.get("template")
        )
        idempotency_key = validate_idempotency_key(
            header(request.headers, "Idempotency-Key")
        )
        with self._keyed_generate_guard(user.username, idempotency_key):
            if idempotency_key:
                existing = self.s.credits.find_idempotent_task(
                    user.username, idempotency_key
                )
                if existing is not None:
                    current = self.s.store.get_user(user.username)
                    return json_response(
                        200,
                        self._generation_payload(
                            existing, current.credits if current else 0, True
                        ),
                    )
            reservation = self._reserve(
                f"gen:{user.username}",
                self.s.config.generate_limit_per_hour,
                3600,
                f"生成太频繁，每小时最多 {self.s.config.generate_limit_per_hour} 张",
            )

            try:
                start = self.s.credits.start_generation(
                    user.username, prompt, size, template, idempotency_key
                )
            except AppError:
                self.s.limiter.release(reservation)
                raise

            if start.duplicate:
                self.s.limiter.release(reservation)
                return json_response(
                    200, self._generation_payload(start.task, start.balance, True)
                )

        try:
            provider_task_id = self.s.provider.create_task(prompt, size)
        except (ProviderError, AppError) as exc:
            logger.error(
                "create task failed task=%s code=%s error=%s",
                start.task.task_id,
                getattr(exc, "provider_code", None),
                exc,
            )
            self.s.credits.refund(start.task.task_id, "provider_failed")
            self.s.limiter.release(reservation)
            raise ProviderError("图片服务暂时不可用，请稍后重试")

        try:
            attached = self.s.credits.attach_provider_task(
                start.task.task_id, provider_task_id
            )
        except Exception:
            logger.exception(
                "failed to persist provider task id task=%s", start.task.task_id
            )
            attached = False
        if not attached:
            self.s.credits.refund(start.task.task_id, "provider_failed")
            self.s.limiter.release(reservation)
            raise ProviderError("任务状态异常，积分已退回", retryable=False)

        return json_response(
            200,
            {
                "task_id": start.task.task_id,
                "credits": start.balance,
                "prompt": prompt,
                "template": template,
                "status": "pending",
            },
        )

    def _save_gallery(self, request: Request) -> Response:
        user = self._authenticate(request)
        data = self._json(request)
        task_id = validate_task_id(data.get("task_id"))
        task = self.s.credits.get_task_for_user(task_id, user.username)
        if task.status != TASK_SUCCEEDED or not task.image_url:
            raise AppError(
                "任务尚未成功，不能保存到画廊",
                code="task_not_succeeded",
                status=409,
            )
        requested_url = data.get("image_url")
        if requested_url is not None and not isinstance(requested_url, str):
            raise AppError(
                "image_url 必须是字符串", code="invalid_request", status=400
            )
        if requested_url and requested_url.strip() and requested_url.strip() != task.image_url:
            raise AppError(
                "image_url 由服务端根据 task_id 确定",
                code="image_url_mismatch",
                status=400,
            )
        prompt = validate_gallery_prompt(data.get("prompt") or task.prompt)
        with self.s.store.transaction() as tx:
            gallery_id = tx.insert_gallery(
                user.username, prompt, task.image_url, task.template, task.task_id
            )
        return json_response(200, {"ok": True, "id": gallery_id})

    def _delete_gallery(self, request: Request, query: dict) -> Response:
        user = self._authenticate(request)
        gallery_id = validate_gallery_id(query.get("id"))
        with self.s.store.transaction() as tx:
            deleted = tx.delete_gallery(gallery_id, user.username)
        if not deleted:
            raise NotFoundError("画廊记录不存在", code="gallery_not_found")
        return json_response(200, {"ok": True})

    def _admin_create_code(self, request: Request) -> Response:
        fail_key = f"admin-fail:{request.client_ip}"
        reservation = self.s.limiter.reserve(
            fail_key, self.s.config.admin_max_failures, self.s.config.admin_window_seconds
        )
        if reservation is None:
            retry = self.s.limiter.retry_after(
                fail_key, self.s.config.admin_window_seconds
            )
            raise RateLimited(
                "尝试过于频繁，请稍后再试",
                headers={"Retry-After": str(max(1, retry))},
            )
        provided = header(request.headers, "X-Admin-Secret")
        if not secrets_match(provided, self.s.config.admin_secret):
            raise ForbiddenError("no access")
        self.s.limiter.reset(fail_key)
        data = self._json(request)
        batch = validate_batch(data.get("batch"))
        credits = validate_admin_credits(data.get("credits"))
        codes = self.s.admin.create_codes(credits, batch)
        logger.info(
            "admin generated %d codes credits=%d request_id=%s",
            len(codes),
            credits,
            request.request_id,
        )
        return json_response(200, {"ok": True, "codes": codes})
