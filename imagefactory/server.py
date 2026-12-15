"""HTTP adapter and process entry point."""
from __future__ import annotations

import logging
import signal
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from typing import Optional

import pymysql

from .api import Api, Services
from .archive import ImageArchiver
from .billing import AccountService, AdminService, CreditService
from .config import Config, ConfigError, load_config, load_dotenv
from .errors import AppError, SchemaError
from .http import (
    Request,
    Response,
    client_ip,
    json_response,
    parse_content_length,
    read_body,
    split_target,
)
from .provider import DashScopeProvider
from .ratelimit import RateLimiter
from .security import TokenService
from .store import MySqlStore

logger = logging.getLogger("imagefactory")


def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
        force=True,
    )


def build_services(config: Config, store=None) -> Services:
    store = store or MySqlStore(config)
    provider = DashScopeProvider(
        config.bailian_api_key,
        config.bailian_url,
        config.bailian_query_url,
        config.image_model,
        allowed_api_hosts=config.bailian_allowed_hosts,
    )
    archiver = None
    if config.image_archive_dir:
        archiver = ImageArchiver(
            config.image_archive_dir, config.public_base_url
        )
    return Services(
        config=config,
        store=store,
        tokens=TokenService(config.jwt_secret, config.jwt_ttl_seconds),
        accounts=AccountService(store, config.init_credits),
        credits=CreditService(store, config.gen_cost),
        admin=AdminService(store),
        provider=provider,
        limiter=RateLimiter(),
        archiver=archiver,
    )


def wait_for_database(store: MySqlStore, config: Config) -> None:
    last_error: Optional[Exception] = None
    for attempt in range(1, config.db_connect_retries + 1):
        try:
            store.ping()
            if config.db_auto_migrate:
                store.ensure_schema()
            else:
                store.check_schema()
            return
        except SchemaError:
            raise
        except pymysql.err.MySQLError as exc:
            last_error = exc
            if attempt < config.db_connect_retries:
                logger.warning(
                    "database not ready (attempt %d/%d): %s",
                    attempt,
                    config.db_connect_retries,
                    exc,
                )
                time.sleep(config.db_retry_delay)
            else:
                break
    raise RuntimeError(f"cannot connect to database: {last_error}")


def start_sweeper(services: Services, stop_event: threading.Event) -> threading.Thread:
    def _run() -> None:
        while not stop_event.wait(services.config.sweep_interval_seconds):
            try:
                refunded = services.credits.refund_stale(
                    services.config.task_timeout_seconds
                )
                if refunded:
                    logger.info("refunded %d stale tasks: %s", len(refunded), refunded)
            except Exception:
                logger.exception("stale task sweep failed")

    thread = threading.Thread(target=_run, name="task-sweeper", daemon=True)
    thread.start()
    return thread


class ApiRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "imagefactory-api"
    sys_version = ""
    timeout = 65

    @property
    def api(self) -> Api:
        return self.server.api  # type: ignore[attr-defined]

    @property
    def config(self) -> Config:
        return self.server.config  # type: ignore[attr-defined]

    def setup(self) -> None:
        self.timeout = self.config.socket_timeout_seconds
        super().setup()

    def send_error(self, code, message=None, explain=None):
        """Return protocol-level errors as JSON with the common headers too."""
        response = json_response(
            int(code),
            {"error": message or "request failed", "code": "protocol_error"},
        )
        response.headers.setdefault("X-Request-Id", uuid.uuid4().hex)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Cache-Control", "no-store")
        self.close_connection = True
        self._write(response)

    def log_message(self, fmt, *args):  # noqa: N802 - stdlib signature
        logger.debug("http %s - %s", self.client_address[0], fmt % args)

    def do_GET(self):  # noqa: N802
        self._handle()

    def do_POST(self):  # noqa: N802
        self._handle()

    def do_DELETE(self):  # noqa: N802
        self._handle()

    def do_PUT(self):  # noqa: N802
        self._handle()

    def do_PATCH(self):  # noqa: N802
        self._handle()

    def do_OPTIONS(self):  # noqa: N802
        self._handle()

    def do_HEAD(self):  # noqa: N802
        self._handle()

    def _handle(self) -> None:
        started = time.monotonic()
        request_id = uuid.uuid4().hex
        peer = self.client_address[0] if self.client_address else "-"
        client = client_ip(self.headers, peer, self.config.trust_proxy)
        status = 500
        byte_count = 0
        username = ""
        dispatched = False
        try:
            if self.headers.get("Transfer-Encoding"):
                raise AppError(
                    "不支持 Transfer-Encoding: chunked",
                    code="unsupported_transfer_encoding",
                    status=400,
                )
            length = parse_content_length(
                self.headers.get("Content-Length"), self.config.max_body_bytes
            )
            body = read_body(self.rfile, length)
            request = Request(
                method="GET" if self.command == "HEAD" else (self.command or ""),
                target=self.path,
                headers=self.headers,
                body=body,
                client_ip=client,
                request_id=request_id,
            )
            dispatched = True
            response = self.api.handle(request)
            username = request.username
        except AppError as exc:
            if not dispatched:
                self.close_connection = True
            response = json_response(
                exc.status,
                {"error": exc.message, "code": exc.code},
                headers=exc.headers,
            )
            response.headers.setdefault("X-Request-Id", request_id)
        except Exception:
            logger.exception("handler error request_id=%s", request_id)
            response = json_response(
                500, {"error": "服务内部错误", "code": "internal"}
            )
            response.headers.setdefault("X-Request-Id", request_id)

        try:
            path, _ = split_target(self.path)
        except Exception:
            path = "/"
        response.headers.setdefault("X-Request-Id", request_id)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        if path.startswith("/api") or path == "/":
            response.headers.setdefault("Cache-Control", "no-store")

        status = response.status
        byte_count = len(response.body or b"")
        self._write(response)
        duration_ms = (time.monotonic() - started) * 1000
        logger.info(
            "access method=%s path=%s status=%s duration_ms=%.1f ip=%s peer=%s "
            "user=%s request_id=%s bytes=%s",
            self.command,
            path[:200].replace("\n", " "),
            status,
            duration_ms,
            client,
            peer,
            username or "-",
            request_id,
            byte_count,
        )

    def _write(self, response: Response) -> None:
        try:
            self.send_response(response.status)
            if response.status not in (204, 304) and response.content_type:
                self.send_header("Content-Type", response.content_type)
            self.send_header("Content-Length", str(len(response.body or b"")))
            self.send_header("Connection", "close")
            for name, value in response.headers.items():
                self.send_header(name, value)
            self.end_headers()
            if response.body and self.command != "HEAD":
                self.wfile.write(response.body)
            self.close_connection = True
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True
        except Exception:
            logger.exception("failed to write response")
            self.close_connection = True


class ApiHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, address, handler_cls, api: Api, config: Config) -> None:
        self.api = api
        self.config = config
        self._slots = threading.BoundedSemaphore(config.max_workers)
        super().__init__(address, handler_cls)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            body = b'{"error":"server busy","code":"busy"}'
            request_id = uuid.uuid4().hex
            response = (
                b"HTTP/1.1 503 Service Unavailable\r\n"
                b"Content-Type: application/json; charset=utf-8\r\n"
                b"X-Content-Type-Options: nosniff\r\n"
                b"Cache-Control: no-store\r\n"
                b"Retry-After: 1\r\n"
                b"X-Request-Id: " + request_id.encode() + b"\r\n"
                b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                b"Connection: close\r\n\r\n" + body
            )
            try:
                request.sendall(response)
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            logger.debug("client disconnected address=%s", client_address[0])
            return
        logger.exception("unhandled error serving address=%s", client_address[0])


def main(argv: Optional[list] = None) -> int:
    try:
        load_dotenv(".env")
        config = load_config()
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    configure_logging(config.log_level)
    if config.allow_insecure_defaults:
        logger.warning(
            "ALLOW_INSECURE_DEFAULTS=1: development secrets are in use. "
            "Never run this mode in production."
        )
    if not config.bailian_api_key:
        logger.warning("BAILIAN_API_KEY is empty; /api/generate will fail")

    store = MySqlStore(config)
    try:
        wait_for_database(store, config)
    except SchemaError as exc:
        logger.error("schema error: %s", exc)
        return 3
    except RuntimeError as exc:
        logger.error("%s", exc)
        return 3

    try:
        services = build_services(config, store=store)
    except OSError as exc:
        logger.error("cannot initialise services: %s", exc)
        return 5
    try:
        refunded = services.credits.refund_stale(config.task_timeout_seconds)
        if refunded:
            logger.info("startup refunded %d stale tasks", len(refunded))
    except Exception:
        logger.exception("startup stale sweep failed")

    stop_event = threading.Event()
    start_sweeper(services, stop_event)
    api = Api(services)

    try:
        server = ApiHTTPServer(
            (config.host, config.port), ApiRequestHandler, api, config
        )
    except OSError as exc:
        logger.error("cannot bind %s:%s: %s", config.host, config.port, exc)
        return 4

    def _stop(signum, frame):
        logger.info("received signal %s, shutting down", signum)
        stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _stop)
            except (ValueError, OSError):  # pragma: no cover - non-main thread
                pass

    logger.info(
        "imagefactory-api %s listening on http://%s:%s model=%s "
        "public_gallery=%s archive=%s",
        "1.0.0",
        config.host,
        config.port,
        config.image_model,
        config.public_gallery,
        bool(config.image_archive_dir),
    )
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:  # pragma: no cover - interactive
        pass
    finally:
        stop_event.set()
        server.server_close()
        logger.info("server stopped")
    return 0
