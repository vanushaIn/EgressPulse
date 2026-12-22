"""SOCKS5 client and synthetic probe engine against local loopback servers."""

from __future__ import annotations

import socket

import pytest

from egresspulse.constants import TRACE_HOST, TRACE_PATH
from egresspulse.probe import (
    SpeedEndpoint,
    endpoint_from_url,
    format_result_line,
    make_direct_factory,
    make_socks_factory,
    measure_download,
    measure_upload,
    parse_target,
    probe_target,
    run_probe,
)
from egresspulse.profiles import PROFILE_PRESETS, ProbeProfile
from egresspulse.socks import (
    ProbeError,
    find_free_port,
    format_address,
    is_port_free,
    is_port_open,
    looks_like_socks5,
    parse_trace_http_response,
    parse_trace_text,
    socks5_connect,
    trace_via_socks,
)

from .helpers import TRACE_BODY, HttpOrigin, RelaySocksServer, free_port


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


# ---------------------------------------------------------------------------
# Port helpers
# ---------------------------------------------------------------------------


def test_port_helpers():
    port = free_port()
    assert is_port_free("127.0.0.1", port)
    assert not is_port_open("127.0.0.1", port, timeout=0.2)
    picked = find_free_port("127.0.0.1", port)
    assert port <= picked <= 65535
    assert format_address("127.0.0.1", 1819) == "127.0.0.1:1819"
    assert format_address("::1", 1819) == "[::1]:1819"
    assert format_address("[::1]", 1819) == "[::1]:1819"


# ---------------------------------------------------------------------------
# SOCKS5 client
# ---------------------------------------------------------------------------


def _http_get_over(sock: socket.socket, port: int) -> bytes:
    sock.sendall(
        f"GET /trace HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode()
    )
    chunks: list[bytes] = []
    while True:
        data = sock.recv(65536)
        if not data:
            break
        chunks.append(data)
    return b"".join(chunks)


def test_socks5_connect_by_ip(origin, relay):
    sock = socks5_connect("127.0.0.1", relay.port, "127.0.0.1", origin.port, timeout=5)
    try:
        response = _http_get_over(sock, origin.port)
    finally:
        sock.close()
    assert response.startswith(b"HTTP/1.1 200")
    assert TRACE_BODY.encode() in response
    assert relay.connections == 1


def test_socks5_connect_by_domain_name(origin, relay):
    sock = socks5_connect("127.0.0.1", relay.port, "localhost", origin.port, timeout=5)
    try:
        response = _http_get_over(sock, origin.port)
    finally:
        sock.close()
    assert b"loc=GB" in response


def test_socks5_connect_reports_proxy_reply_error():
    failing = RelaySocksServer(reply=5)
    failing.start()
    try:
        with pytest.raises(ProbeError, match="connection refused"):
            socks5_connect("127.0.0.1", failing.port, "127.0.0.1", 80, timeout=3)
    finally:
        failing.stop()


def test_socks5_connect_rejects_non_socks_peer(origin):
    # An HTTP origin accepts the TCP connection but never answers a SOCKS greeting.
    with pytest.raises(ProbeError, match="timed out"):
        socks5_connect("127.0.0.1", origin.port, "127.0.0.1", 80, timeout=0.4)


def test_looks_like_socks5(relay, origin):
    assert looks_like_socks5("127.0.0.1", relay.port) is True
    assert looks_like_socks5("127.0.0.1", free_port(), timeout=0.3) is False
    # An HTTP server does not answer a SOCKS greeting.
    assert looks_like_socks5("127.0.0.1", origin.port, timeout=0.3) is False


# ---------------------------------------------------------------------------
# Trace parsing
# ---------------------------------------------------------------------------


def test_parse_trace_text():
    fields = parse_trace_text(TRACE_BODY)
    assert fields["ip"] == "203.0.113.7"
    assert fields["loc"] == "GB"
    assert fields["colo"] == "LHR"
    with pytest.raises(ProbeError):
        parse_trace_text("loc=GB\n")


def test_parse_trace_http_response_content_length_and_chunked():
    body = TRACE_BODY.encode()
    plain = (
        b"HTTP/1.1 200 OK\r\nContent-Length: "
        + str(len(body)).encode()
        + b"\r\n\r\n"
        + body
    )
    assert parse_trace_http_response(plain)["loc"] == "GB"

    chunked = (
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
        + f"{len(body):x}\r\n".encode()
        + body
        + b"\r\n0\r\n\r\n"
    )
    assert parse_trace_http_response(chunked)["colo"] == "LHR"


def test_parse_trace_http_response_errors():
    with pytest.raises(ProbeError, match="incomplete"):
        parse_trace_http_response(b"HTTP/1.1 200 OK\r\n")
    with pytest.raises(ProbeError, match="HTTP 503"):
        parse_trace_http_response(b"HTTP/1.1 503 Unavailable\r\n\r\n")
    with pytest.raises(ProbeError, match="malformed"):
        parse_trace_http_response(b"NOT-HTTP\r\n\r\n")


def test_trace_via_socks_reports_connection_error():
    port = free_port()
    with pytest.raises(ProbeError):
        trace_via_socks("127.0.0.1", port, timeout=1.0, host=TRACE_HOST, path=TRACE_PATH)


# ---------------------------------------------------------------------------
# Target probe
# ---------------------------------------------------------------------------


def test_parse_target():
    target = parse_target("https://example.org:8443/health?x=1")
    assert target.scheme == "https"
    assert target.host == "example.org"
    assert target.port == 8443
    assert target.path == "/health?x=1"
    assert target.use_tls is True

    plain = parse_target("http://127.0.0.1/trace")
    assert plain.port == 80 and plain.use_tls is False

    with pytest.raises(ProbeError, match="scheme"):
        parse_target("ftp://example.org/")
    with pytest.raises(ProbeError, match="host"):
        parse_target("https:///nohost")


def test_probe_target_direct(origin):
    result = probe_target(f"{origin.base_url}/trace", timeout=5)
    assert result.success is True
    assert result.status == 200
    assert result.error is None
    assert result.rtt_ms is not None and result.rtt_ms >= 0
    assert result.tls_ms is None  # plain HTTP origin
    assert result.fields["loc"] == "GB"


def test_probe_target_via_socks(origin, relay):
    result = probe_target(f"{origin.base_url}/trace", socks_port=relay.port, timeout=5)
    assert result.success is True
    assert result.fields["colo"] == "LHR"
    assert relay.connections == 1


def test_probe_target_chunked_response(origin):
    result = probe_target(f"{origin.base_url}/chunked-trace", timeout=5)
    assert result.success is True
    assert result.fields["ip"] == "203.0.113.7"


def test_probe_target_http_error(origin):
    result = probe_target(f"{origin.base_url}/status/503", timeout=5)
    assert result.success is False
    assert result.status == 503
    assert result.error == "HTTP 503"


def test_probe_target_connection_refused():
    result = probe_target(f"http://127.0.0.1:{free_port()}/trace", timeout=2)
    assert result.success is False
    assert result.error


# ---------------------------------------------------------------------------
# Throughput
# ---------------------------------------------------------------------------


def test_endpoint_from_url():
    endpoint = endpoint_from_url("https://speed.cloudflare.com")
    assert endpoint.host == "speed.cloudflare.com"
    assert endpoint.port == 443
    assert endpoint.use_tls is True
    assert endpoint.down_url_path(1024) == "/__down?bytes=1024"
    assert endpoint.up_path == "/__up"

    prefixed = endpoint_from_url("http://127.0.0.1:9000/speed/")
    assert prefixed.down_path == "/speed/__down?bytes={size}"
    assert prefixed.up_path == "/speed/__up"


def _local_endpoint(origin: HttpOrigin) -> SpeedEndpoint:
    return SpeedEndpoint(host="127.0.0.1", port=origin.port, use_tls=False)


def test_measure_download_direct(origin):
    result = measure_download(
        make_direct_factory(5), _local_endpoint(origin), 65536, path="direct", timeout=5
    )
    assert result.ok is True
    assert result.direction == "download"
    assert result.bytes == 65536
    assert result.mbps > 0


def test_measure_download_via_socks(origin, relay):
    result = measure_download(
        make_socks_factory("127.0.0.1", relay.port, 5),
        _local_endpoint(origin),
        32768,
        path="socks5",
        timeout=5,
    )
    assert result.ok is True
    assert result.bytes == 32768
    assert relay.connections >= 1


def test_measure_upload_via_socks(origin, relay):
    result = measure_upload(
        make_socks_factory("127.0.0.1", relay.port, 5),
        _local_endpoint(origin),
        16384,
        path="socks5",
        timeout=5,
    )
    assert result.ok is True
    assert result.direction == "upload"
    assert result.bytes == 16384
    assert result.mbps > 0
    uploads = [item for item in origin.snapshot() if item["path"] == "/__up"]
    assert len(uploads) == 1
    assert uploads[0]["method"] == "POST"
    assert len(uploads[0]["body"]) == 16384


def test_measure_download_http_error(origin):
    endpoint = SpeedEndpoint(
        host="127.0.0.1",
        port=origin.port,
        use_tls=False,
        down_path="/status/500?bytes={size}",
    )
    result = measure_download(make_direct_factory(5), endpoint, 1024, path="direct", timeout=5)
    assert result.ok is False
    assert result.mbps == 0.0
    assert "HTTP 500" in (result.error or "")


def test_measure_upload_connection_refused():
    endpoint = SpeedEndpoint(host="127.0.0.1", port=free_port(), use_tls=False)
    result = measure_upload(make_direct_factory(1), endpoint, 1024, path="direct", timeout=1)
    assert result.ok is False
    assert result.bytes == 0


# ---------------------------------------------------------------------------
# Aggregate probe
# ---------------------------------------------------------------------------


def _local_profile(origin: HttpOrigin, **overrides) -> ProbeProfile:
    defaults = dict(
        name="local-probe",
        transport="h2",
        fallback=None,
        targets=(f"{origin.base_url}/trace",),
        speed_target=origin.base_url,
        download_bytes=32768,
        upload_bytes=16384,
        expected_region="GB",
    )
    defaults.update(overrides)
    return ProbeProfile(**defaults)


def test_run_probe_direct(origin):
    profile = _local_profile(origin)
    result = run_probe(profile, timeout=5, direct=True)
    assert result.success is True
    assert result.transport == "direct"
    assert result.profile == "local-probe"
    assert result.rtt_ms is not None
    assert result.download_mbps is not None and result.download_mbps > 0
    assert result.upload_mbps is not None and result.upload_mbps > 0
    assert result.download_ok is True and result.upload_ok is True
    assert result.observed_region == "GB"
    assert result.expected_region == "GB"
    assert result.geo_match is True
    assert result.error is None
    payload = result.to_dict()
    assert payload["targets"][0]["fields"]["loc"] == "GB"
    assert "profile=local-probe" in format_result_line(result)


def test_run_probe_via_socks(origin, relay):
    profile = _local_profile(origin)
    result = run_probe(
        profile,
        socks_host="127.0.0.1",
        socks_port=relay.port,
        timeout=5,
        transport="h3",
    )
    assert result.success is True
    assert result.transport == "h3"
    assert result.geo_match is True
    assert relay.connections >= 3  # trace + download + upload


def test_run_probe_region_mismatch(origin):
    profile = _local_profile(origin, expected_region="DE")
    result = run_probe(profile, timeout=5, direct=True)
    assert result.success is True
    assert result.observed_region == "GB"
    assert result.geo_match is False


def test_run_probe_failure_records_error(origin):
    profile = _local_profile(
        origin,
        targets=(f"{origin.base_url}/status/500",),
        speed_target=None,
        download_bytes=0,
        upload_bytes=0,
    )
    result = run_probe(profile, timeout=5, direct=True)
    assert result.success is False
    assert result.download_mbps is None
    assert result.upload_mbps is None
    assert "HTTP 500" in (result.error or "")
    assert "status=FAIL" in format_result_line(result)


def test_run_probe_without_speed_test(origin):
    profile = _local_profile(origin, speed_target=None, download_bytes=0, upload_bytes=0)
    result = run_probe(profile, timeout=5, direct=True)
    assert result.success is True
    assert result.download_mbps is None and result.upload_mbps is None
    assert result.download_ok is None and result.upload_ok is None


def test_run_probe_speed_failure_marks_probe_failed(origin):
    profile = _local_profile(origin, speed_target=f"http://127.0.0.1:{free_port()}")
    result = run_probe(profile, timeout=2, direct=True)
    assert result.success is False
    assert result.download_ok is False
    assert "download:" in (result.error or "")
    assert "upload:" in (result.error or "")


def test_presets_construct_valid_probe_profiles():
    for profile in PROFILE_PRESETS.values():
        assert isinstance(profile, ProbeProfile)
        assert profile.targets[0].startswith("https://")
