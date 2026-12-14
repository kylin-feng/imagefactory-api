import socket
import threading
from contextlib import contextmanager

from imagefactory.server import ApiHTTPServer, ApiRequestHandler


@contextmanager
def running_server(harness):
    server = ApiHTTPServer(
        ("127.0.0.1", 0), ApiRequestHandler, harness.api, harness.config
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def read_all(sock):
    chunks = []
    while True:
        try:
            chunk = sock.recv(4096)
        except (ConnectionResetError, ConnectionAbortedError):
            break
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def send_raw(port, payload):
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(payload)
        return read_all(sock).decode("utf-8", "replace")


def test_body_length_errors_return_json_with_common_headers(harness):
    with running_server(harness) as port:
        bad_length = send_raw(
            port,
            b"POST /api/register HTTP/1.1\r\nHost: x\r\nContent-Length: abc\r\n\r\n",
        )
        assert bad_length.startswith("HTTP/1.1 400")
        assert '"code":"invalid_content_length"' in bad_length
        assert "X-Content-Type-Options: nosniff" in bad_length
        assert "Cache-Control: no-store" in bad_length
        assert "X-Request-Id:" in bad_length
        assert "Connection: close" in bad_length

        too_large = send_raw(
            port,
            b"POST /api/register HTTP/1.1\r\nHost: x\r\n"
            b"Content-Length: 99999999\r\n\r\n",
        )
        assert too_large.startswith("HTTP/1.1 413")
        assert '"code":"payload_too_large"' in too_large
        assert "X-Content-Type-Options: nosniff" in too_large


def test_server_closes_keep_alive_connections(harness):
    with running_server(harness) as port:
        response = send_raw(
            port, b"GET /api/health HTTP/1.1\r\nHost: x\r\n\r\n"
        )
        assert response.startswith("HTTP/1.1 200")
        assert "Connection: close" in response
        assert '"status":"ok"' in response


def test_busy_server_returns_503_with_expected_headers(harness_factory):
    harness = harness_factory(max_workers=1)
    with running_server(harness) as port:
        idle = socket.create_connection(("127.0.0.1", port), timeout=5)
        try:
            # Give the server time to accept the idle connection and take the
            # only worker slot; the connection then blocks waiting for a request.
            threading.Event().wait(0.2)
            response = send_raw(
                port, b"GET /api/health HTTP/1.1\r\nHost: x\r\n\r\n"
            )
            assert response.startswith("HTTP/1.1 503")
            assert '"code":"busy"' in response
            assert "X-Content-Type-Options: nosniff" in response
            assert "Cache-Control: no-store" in response
            assert "Retry-After: 1" in response
            assert "X-Request-Id:" in response
        finally:
            idle.close()


def test_protocol_errors_are_json_and_do_not_kill_server(harness):
    # urllib's BaseHTTPRequestHandler has no TRACE handler; our send_error
    # override must still return JSON + common headers.
    with running_server(harness) as port:
        trace = send_raw(
            port,
            b"TRACE /api/health HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n",
        )
        assert trace.startswith("HTTP/1.1 501")
        assert '"code":"protocol_error"' in trace
        assert "X-Content-Type-Options: nosniff" in trace
        assert "Cache-Control: no-store" in trace
        assert "X-Request-Id:" in trace

        response = send_raw(
            port, b"GET /api/health HTTP/1.1\r\nHost: x\r\n\r\n"
        )
        assert response.startswith("HTTP/1.1 200")
