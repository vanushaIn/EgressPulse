"""Opt-in lab bridge: loopback enforcement and HTTP-over-SOCKS forwarding."""

from __future__ import annotations

import logging
import socket
import time

import pytest

from egresspulse.lab_bridge import LabBridge

from .helpers import TRACE_BODY, HttpOrigin, RelaySocksServer, free_port

LOGGER = logging.getLogger("test.lab_bridge")


@pytest.fixture()
def origin():
    server = HttpOrigin()
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture()
def relay():
    server = RelaySocksServer()
    server.start()
    try:
        yield server
    finally:
        server.stop()


def _start_bridge(socks_port: int, **kwargs) -> LabBridge:
    bridge = LabBridge("127.0.0.1", socks_port, LOGGER, listen_port=0, **kwargs)
    bridge.start()
    return bridge


def _recv_until(sock: socket.socket, marker: bytes, limit: int = 256 * 1024) -> bytes:
    data = bytearray()
    while marker not in data:
        chunk = sock.recv(65536)
        if not chunk:
            break
        data.extend(chunk)
        if len(data) > limit:
            break
    return bytes(data)


def _read_all(sock: socket.socket) -> bytes:
    sock.settimeout(8.0)
    chunks: list[bytes] = []
    while True:
        try:
            chunk = sock.recv(65536)
        except TimeoutError:
            break
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def test_bridge_rejects_non_loopback_listen_host():
    with pytest.raises(ValueError, match="loopback"):
        LabBridge("127.0.0.1", 1819, LOGGER, listen_host="0.0.0.0")
    with pytest.raises(ValueError, match="loopback"):
        LabBridge("127.0.0.1", 1819, LOGGER, listen_host="192.168.1.10")


def test_bridge_connect_tunnel(origin, relay):
    bridge = _start_bridge(relay.port, idle_timeout=10)
    try:
        assert bridge.port > 0
        assert bridge.address == f"127.0.0.1:{bridge.port}"
        with socket.create_connection(("127.0.0.1", bridge.port), timeout=5) as sock:
            sock.sendall(
                f"CONNECT 127.0.0.1:{origin.port} HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{origin.port}\r\n\r\n".encode()
            )
            head = _recv_until(sock, b"\r\n\r\n")
            assert head.startswith(b"HTTP/1.1 200")
            assert b"LabBridge" in head
            sock.sendall(
                f"GET /trace HTTP/1.1\r\nHost: 127.0.0.1:{origin.port}\r\n"
                "Connection: close\r\n\r\n".encode()
            )
            response = _read_all(sock)
        assert response.startswith(b"HTTP/1.1 200")
        assert TRACE_BODY.encode() in response
        deadline = time.monotonic() + 3.0
        while bridge.active_connections and time.monotonic() < deadline:
            time.sleep(0.02)
        snapshot = bridge.metrics()
        assert snapshot["total_connections"] == 1
        assert snapshot["active_connections"] == 0
        assert snapshot["tx_bytes"] > 0
        assert snapshot["rx_bytes"] >= len(TRACE_BODY)
        assert snapshot["errors"] == 0
    finally:
        bridge.stop()
        bridge.stop()  # idempotent


def test_bridge_absolute_form_get_rewrites_headers(origin, relay):
    bridge = _start_bridge(relay.port)
    try:
        with socket.create_connection(("127.0.0.1", bridge.port), timeout=5) as sock:
            sock.sendall(
                f"GET http://127.0.0.1:{origin.port}/trace HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{origin.port}\r\n"
                "Proxy-Connection: keep-alive\r\n"
                "X-Probe: yes\r\n\r\n".encode()
            )
            response = _read_all(sock)
        assert response.startswith(b"HTTP/1.1 200")
        assert TRACE_BODY.encode() in response
        recorded = [item for item in origin.snapshot() if item["path"] == "/trace"]
        assert len(recorded) == 1
        assert recorded[0]["method"] == "GET"
        assert "proxy-connection" not in recorded[0]["headers"]
        assert recorded[0]["headers"]["x-probe"] == "yes"
    finally:
        bridge.stop()


def test_bridge_forwards_content_length_body(origin, relay):
    bridge = _start_bridge(relay.port)
    payload = b"egresspulse-upload-" * 512
    try:
        with socket.create_connection(("127.0.0.1", bridge.port), timeout=5) as sock:
            head = (
                f"PUT http://127.0.0.1:{origin.port}/echo HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{origin.port}\r\n"
                f"Content-Length: {len(payload)}\r\n\r\n"
            ).encode()
            sock.sendall(head + payload)
            response = _read_all(sock)
        assert response.startswith(b"HTTP/1.1 200")
        assert response.endswith(payload)
        recorded = [item for item in origin.snapshot() if item["path"] == "/echo"]
        assert len(recorded) == 1
        assert recorded[0]["method"] == "PUT"
        assert recorded[0]["body"] == payload
        assert bridge.metrics()["tx_bytes"] >= len(payload)
    finally:
        bridge.stop()


def test_bridge_streams_chunked_upload(origin, relay):
    bridge = _start_bridge(relay.port)
    chunks = [b"first-chunk-" * 100, b"second-chunk-" * 200, b"tail"]
    expected = b"".join(chunks)
    try:
        with socket.create_connection(("127.0.0.1", bridge.port), timeout=5) as sock:
            head = (
                f"POST http://127.0.0.1:{origin.port}/echo HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{origin.port}\r\n"
                "Transfer-Encoding: chunked\r\n\r\n"
            ).encode()
            body = bytearray()
            for chunk in chunks:
                body.extend(f"{len(chunk):x}\r\n".encode())
                body.extend(chunk)
                body.extend(b"\r\n")
            body.extend(b"0\r\n\r\n")
            sock.sendall(head + bytes(body))
            response = _read_all(sock)
        assert response.startswith(b"HTTP/1.1 200")
        assert response.endswith(expected)
        recorded = [item for item in origin.snapshot() if item["path"] == "/echo"]
        assert recorded and recorded[0]["body"] == expected
        assert recorded[0]["headers"].get("transfer-encoding") == "chunked"
    finally:
        bridge.stop()


def test_bridge_returns_502_when_socks_fails():
    failing = RelaySocksServer(reply=5)
    failing.start()
    bridge = _start_bridge(failing.port)
    try:
        with socket.create_connection(("127.0.0.1", bridge.port), timeout=5) as sock:
            sock.sendall(
                b"GET http://example.invalid/trace HTTP/1.1\r\n"
                b"Host: example.invalid\r\n\r\n"
            )
            response = _read_all(sock)
        assert response.startswith(b"HTTP/1.1 502")
        assert b"SOCKS5" in response
        assert bridge.metrics()["errors"] >= 1
    finally:
        bridge.stop()
        failing.stop()


def test_bridge_rejects_unsupported_and_malformed_requests(origin, relay):
    bridge = _start_bridge(relay.port)
    try:
        with socket.create_connection(("127.0.0.1", bridge.port), timeout=5) as sock:
            sock.sendall(
                f"TRACE http://127.0.0.1:{origin.port}/trace HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{origin.port}\r\n\r\n".encode()
            )
            assert _read_all(sock).startswith(b"HTTP/1.1 405")

        with socket.create_connection(("127.0.0.1", bridge.port), timeout=5) as sock:
            sock.sendall(b"GET /relative HTTP/1.1\r\nHost: x\r\n\r\n")
            assert _read_all(sock).startswith(b"HTTP/1.1 400")

        with socket.create_connection(("127.0.0.1", bridge.port), timeout=5) as sock:
            sock.sendall(b"CONNECT no-port HTTP/1.1\r\n\r\n")
            assert _read_all(sock).startswith(b"HTTP/1.1 400")

        with socket.create_connection(("127.0.0.1", bridge.port), timeout=5) as sock:
            sock.sendall(b"GARBAGE\r\n\r\n")
            assert _read_all(sock).startswith(b"HTTP/1.1 400")
    finally:
        bridge.stop()


def test_bridge_reports_under_load(origin, relay):
    bridge = _start_bridge(relay.port)
    try:
        assert bridge.is_under_load() is False
        assert bridge.active_connections == 0
        assert bridge.total_connections == 0
        # A connection that has sent only part of its request is active and
        # counts as load until it finishes or goes idle.
        sock = socket.create_connection(("127.0.0.1", bridge.port), timeout=5)
        try:
            sock.sendall(b"GET http://127.0.0.1:%d/trace HTTP/1.1\r\n" % origin.port)
            deadline = time.monotonic() + 2.0
            while bridge.active_connections == 0 and time.monotonic() < deadline:
                time.sleep(0.01)
            assert bridge.active_connections == 1
            assert bridge.is_under_load() is True
            assert bridge.metrics()["under_load"] is True
        finally:
            sock.close()
        deadline = time.monotonic() + 3.0
        while bridge.active_connections and time.monotonic() < deadline:
            time.sleep(0.02)
        assert bridge.active_connections == 0
        assert bridge.is_under_load() is False

        with socket.create_connection(("127.0.0.1", bridge.port), timeout=5) as sock:
            sock.sendall(
                f"GET http://127.0.0.1:{origin.port}/trace HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{origin.port}\r\n\r\n".encode()
            )
            _read_all(sock)
        snapshot = bridge.metrics()
        assert snapshot["total_connections"] == 2
        assert snapshot["avg_download_mbps"] >= 0
        assert snapshot["chunk_size"] == 64 * 1024
    finally:
        bridge.stop()


def test_bridge_parse_authority_ipv6():
    assert LabBridge._parse_authority("[::1]:8080") == ("::1", 8080)
    assert LabBridge._parse_authority("example.org:443") == ("example.org", 443)
    assert LabBridge._parse_authority("example.org") == (None, 0)
    assert LabBridge._parse_authority("[::1]") == (None, 0)
    assert LabBridge._parse_authority("host:0") == (None, 0)


def test_bridge_start_failure_on_busy_port(origin, relay):
    bridge = _start_bridge(relay.port)
    second = LabBridge(
        "127.0.0.1", relay.port, LOGGER, listen_host="127.0.0.1", listen_port=bridge.port
    )
    try:
        with pytest.raises(OSError):
            second.start()
    finally:
        bridge.stop()
        second.stop()


def test_bridge_handles_socks_endpoint_down(origin):
    bridge = _start_bridge(free_port(), connect_timeout=1.0)
    try:
        with socket.create_connection(("127.0.0.1", bridge.port), timeout=5) as sock:
            sock.sendall(
                f"GET http://127.0.0.1:{origin.port}/trace HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{origin.port}\r\n\r\n".encode()
            )
            response = _read_all(sock)
        assert response.startswith(b"HTTP/1.1 502")
    finally:
        bridge.stop()
