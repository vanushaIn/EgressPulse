"""Synthetic probe engine: connectivity, TLS handshake, download and upload.

Every measurement goes through a socket factory, so the same code runs over
the upstream SOCKS5 transport or directly (baseline/control-plane mode).
"""

from __future__ import annotations

import socket
import ssl
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from urllib.parse import urlsplit

from .constants import (
    DEFAULT_TIMEOUT,
)
from .profiles import ProbeProfile
from .socks import ProbeError, parse_trace_text, socks5_connect

USER_AGENT = "EgressPulse/1.0"
STREAM_CHUNK = 64 * 1024

SocketFactory = Callable[[str, int], socket.socket]


@dataclass(frozen=True)
class Target:
    url: str
    scheme: str
    host: str
    port: int
    path: str
    use_tls: bool


def parse_target(url: str) -> Target:
    parsed = urlsplit(url)
    scheme = (parsed.scheme or "https").lower()
    if scheme not in ("http", "https"):
        raise ProbeError(f"unsupported target scheme: {scheme!r}")
    host = parsed.hostname
    if not host:
        raise ProbeError(f"target URL has no host: {url!r}")
    use_tls = scheme == "https"
    port = parsed.port or (443 if use_tls else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    return Target(url=url, scheme=scheme, host=host, port=int(port), path=path, use_tls=use_tls)


# ---------------------------------------------------------------------------
# Socket factories
# ---------------------------------------------------------------------------


def make_socks_factory(proxy_host: str, proxy_port: int, timeout: float) -> SocketFactory:
    def connect(host: str, port: int) -> socket.socket:
        return socks5_connect(proxy_host, int(proxy_port), host, int(port), timeout=timeout)

    return connect


def make_direct_factory(timeout: float) -> SocketFactory:
    def connect(host: str, port: int) -> socket.socket:
        return socket.create_connection((host, int(port)), timeout=timeout)

    return connect


# ---------------------------------------------------------------------------
# Minimal HTTP/1.1 helpers
# ---------------------------------------------------------------------------


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < size:
        data = sock.recv(size - len(chunks))
        if not data:
            raise ProbeError("connection closed before the response was complete")
        chunks.extend(data)
    return bytes(chunks)


def _read_head(sock: socket.socket, limit: int = 64 * 1024) -> tuple[bytes, float]:
    data = bytearray()
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            raise ProbeError("connection closed before response headers")
        if not data:
            first_byte = time.monotonic()
        data.extend(chunk)
        if len(data) > limit:
            raise ProbeError("response headers are too large")
    return bytes(data), first_byte


def _parse_head(data: bytes) -> tuple[int, dict[str, str], bytes]:
    head, _, rest = data.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    parts = lines[0].decode("latin-1", "replace").split(" ", 2)
    if len(parts) < 2 or not parts[1].isdigit():
        raise ProbeError(f"malformed HTTP status line: {lines[0]!r}")
    status = int(parts[1])
    headers: dict[str, str] = {}
    for raw in lines[1:]:
        name, sep, value = raw.partition(b":")
        if sep:
            headers[name.decode("latin-1").strip().lower()] = value.decode("latin-1").strip()
    return status, headers, rest


def _read_chunked(sock: socket.socket, initial: bytes, limit: int) -> bytes:
    buffer = bytearray(initial)
    body = bytearray()

    def need(size: int) -> None:
        while len(buffer) < size:
            chunk = sock.recv(max(STREAM_CHUNK, size - len(buffer)))
            if not chunk:
                raise ProbeError("connection closed inside a chunked response")
            buffer.extend(chunk)

    while len(body) < limit:
        while b"\r\n" not in buffer:
            chunk = sock.recv(STREAM_CHUNK)
            if not chunk:
                raise ProbeError("connection closed inside a chunked response")
            buffer.extend(chunk)
        index = buffer.find(b"\r\n")
        line = bytes(buffer[:index])
        del buffer[: index + 2]
        size_text = line.split(b";", 1)[0].strip()
        try:
            size = int(size_text, 16) if size_text else 0
        except ValueError as exc:
            raise ProbeError("malformed chunked response") from exc
        if size == 0:
            break
        need(size + 2)
        body.extend(buffer[:size])
        del buffer[: size + 2]
    return bytes(body[:limit])


def _read_body(sock: socket.socket, headers: dict[str, str], initial: bytes, limit: int) -> bytes:
    encoding = headers.get("transfer-encoding", "").lower()
    if "chunked" in encoding:
        return _read_chunked(sock, initial, limit)
    length_text = headers.get("content-length", "").strip()
    if length_text.isdigit():
        length = min(int(length_text), limit)
        body = bytearray(initial[:length])
        while len(body) < length:
            chunk = sock.recv(min(STREAM_CHUNK, length - len(body)))
            if not chunk:
                break
            body.extend(chunk)
        return bytes(body[:length])
    body = bytearray(initial[:limit])
    while len(body) < limit:
        chunk = sock.recv(STREAM_CHUNK)
        if not chunk:
            break
        body.extend(chunk)
    return bytes(body[:limit])


def _wrap_tls(raw: socket.socket, host: str, timeout: float) -> tuple[socket.socket, float]:
    context = ssl.create_default_context()
    raw.settimeout(timeout)
    started = time.monotonic()
    try:
        tls = context.wrap_socket(raw, server_hostname=host)
    except BaseException:
        raw.close()
        raise
    return tls, (time.monotonic() - started) * 1000.0


def _host_header(host: str, port: int, use_tls: bool) -> str:
    default_port = (use_tls and port == 443) or (not use_tls and port == 80)
    value = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return value if default_port else f"{value}:{port}"


def _send_request_head(
    sock: socket.socket,
    method: str,
    host: str,
    port: int,
    path: str,
    use_tls: bool,
    extra: dict[str, str] | None = None,
) -> None:
    lines = [
        f"{method} {path} HTTP/1.1",
        f"Host: {_host_header(host, port, use_tls)}",
        f"User-Agent: {USER_AGENT}",
        "Accept: */*",
        "Connection: close",
    ]
    for name, value in (extra or {}).items():
        lines.append(f"{name}: {value}")
    sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))


# ---------------------------------------------------------------------------
# Connectivity + TLS probe
# ---------------------------------------------------------------------------


@dataclass
class TargetProbe:
    target: str
    success: bool
    status: int | None = None
    rtt_ms: float | None = None
    tls_ms: float | None = None
    fields: dict[str, str] = field(default_factory=dict)
    error: str | None = None


def probe_target(
    url: str,
    *,
    socks_host: str = "127.0.0.1",
    socks_port: int | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> TargetProbe:
    """Request one target and measure TLS handshake and time to first byte."""
    target = parse_target(url)
    raw: socket.socket | None = None
    sock: socket.socket | None = None
    tls_ms: float | None = None
    try:
        if socks_port is not None:
            raw = socks5_connect(socks_host, int(socks_port), target.host, target.port, timeout=timeout)
        else:
            raw = socket.create_connection((target.host, target.port), timeout=timeout)
        sock = raw
        if target.use_tls:
            sock, tls_ms = _wrap_tls(raw, target.host, timeout)
        sock.settimeout(timeout)
        _send_request_head(
            sock, "GET", target.host, target.port, target.path, target.use_tls
        )
        sent_at = time.monotonic()
        raw_head, first_byte = _read_head(sock)
        rtt_ms = max(0.0, (first_byte - sent_at) * 1000.0)
        status, headers, rest = _parse_head(raw_head)
        body = _read_body(sock, headers, rest, limit=128 * 1024)
        if not 200 <= status < 300:
            return TargetProbe(
                target=url,
                success=False,
                status=status,
                rtt_ms=round(rtt_ms, 2),
                tls_ms=round(tls_ms, 2) if tls_ms is not None else None,
                error=f"HTTP {status}",
            )
        fields: dict[str, str] = {}
        text = body.decode("utf-8", "replace")
        if "=" in text:
            try:
                fields = parse_trace_text(text)
            except ProbeError:
                fields = {}
        return TargetProbe(
            target=url,
            success=True,
            status=status,
            rtt_ms=round(rtt_ms, 2),
            tls_ms=round(tls_ms, 2) if tls_ms is not None else None,
            fields=fields,
        )
    except ProbeError as exc:
        return TargetProbe(
            target=url,
            success=False,
            tls_ms=round(tls_ms, 2) if tls_ms is not None else None,
            error=str(exc),
        )
    except ssl.SSLError as exc:
        return TargetProbe(
            target=url,
            success=False,
            tls_ms=round(tls_ms, 2) if tls_ms is not None else None,
            error=f"TLS error: {exc}",
        )
    except TimeoutError:
        return TargetProbe(
            target=url,
            success=False,
            tls_ms=round(tls_ms, 2) if tls_ms is not None else None,
            error="timeout",
        )
    except OSError as exc:
        return TargetProbe(
            target=url,
            success=False,
            tls_ms=round(tls_ms, 2) if tls_ms is not None else None,
            error=str(exc),
        )
    finally:
        for item in (sock, raw):
            if item is not None:
                try:
                    item.close()
                except OSError:
                    pass


# ---------------------------------------------------------------------------
# Throughput measurements
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SpeedEndpoint:
    host: str
    port: int
    use_tls: bool = True
    down_path: str = "/__down?bytes={size}"
    up_path: str = "/__up"

    def down_url_path(self, size: int) -> str:
        return self.down_path.format(size=int(size))


def endpoint_from_url(url: str) -> SpeedEndpoint:
    target = parse_target(url)
    base = target.path.rstrip("/")
    if base == "/":
        base = ""
    down = f"{base}/__down?bytes={{size}}"
    up = f"{base}/__up"
    return SpeedEndpoint(
        host=target.host,
        port=target.port,
        use_tls=target.use_tls,
        down_path=down,
        up_path=up,
    )


DEFAULT_SPEED_ENDPOINT = SpeedEndpoint(
    host="speed.cloudflare.com",
    port=443,
    use_tls=True,
    down_path="/__down?bytes={size}",
    up_path="/__up",
)


@dataclass
class SpeedResult:
    direction: str  # "download" | "upload"
    path: str  # "socks5" | "direct"
    bytes: int
    seconds: float
    mbps: float
    ok: bool = True
    error: str | None = None


def measure_download(
    factory: SocketFactory,
    endpoint: SpeedEndpoint,
    size_bytes: int,
    *,
    path: str,
    timeout: float = DEFAULT_TIMEOUT,
    chunk_size: int = STREAM_CHUNK,
) -> SpeedResult:
    """Download ``size_bytes`` (or the server's whole body) and compute Mbit/s."""
    size_bytes = max(1, int(size_bytes))
    chunk_size = max(8 * 1024, int(chunk_size))
    raw: socket.socket | None = None
    sock: socket.socket | None = None
    started = time.monotonic()
    try:
        raw = factory(endpoint.host, endpoint.port)
        sock = raw
        if endpoint.use_tls:
            sock, _tls_ms = _wrap_tls(raw, endpoint.host, timeout)
        sock.settimeout(timeout)
        _send_request_head(
            sock,
            "GET",
            endpoint.host,
            endpoint.port,
            endpoint.down_url_path(size_bytes),
            endpoint.use_tls,
        )
        raw_head, _first_byte = _read_head(sock)
        status, headers, rest = _parse_head(raw_head)
        if status != 200:
            raise ProbeError(f"speed endpoint returned HTTP {status}")
        received = len(rest)
        encoding = headers.get("transfer-encoding", "").lower()
        length_text = headers.get("content-length", "").strip()
        if "chunked" in encoding:
            received = len(_read_chunked(sock, rest, limit=max(size_bytes * 2, 1024 * 1024)))
        elif length_text.isdigit():
            length = int(length_text)
            remaining = max(0, length - received)
            while remaining > 0:
                data = sock.recv(min(chunk_size, remaining))
                if not data:
                    break
                received += len(data)
                remaining -= len(data)
        else:
            while True:
                data = sock.recv(chunk_size)
                if not data:
                    break
                received += len(data)
        elapsed = max(1e-6, time.monotonic() - started)
        if received <= 0:
            raise ProbeError("speed endpoint returned an empty body")
        mbps = received * 8.0 / elapsed / 1_000_000.0
        return SpeedResult(
            direction="download",
            path=path,
            bytes=received,
            seconds=round(elapsed, 3),
            mbps=round(mbps, 2),
        )
    except (ProbeError, OSError, ssl.SSLError) as exc:
        elapsed = max(1e-6, time.monotonic() - started)
        return SpeedResult(
            direction="download",
            path=path,
            bytes=0,
            seconds=round(elapsed, 3),
            mbps=0.0,
            ok=False,
            error=str(exc),
        )
    finally:
        for item in (sock, raw):
            if item is not None:
                try:
                    item.close()
                except OSError:
                    pass


def measure_upload(
    factory: SocketFactory,
    endpoint: SpeedEndpoint,
    size_bytes: int,
    *,
    path: str,
    timeout: float = DEFAULT_TIMEOUT,
    chunk_size: int = STREAM_CHUNK,
) -> SpeedResult:
    """Upload ``size_bytes`` with POST and compute Mbit/s (body to response)."""
    size_bytes = max(1, int(size_bytes))
    chunk_size = max(8 * 1024, min(int(chunk_size), 256 * 1024))
    payload = b"\0" * chunk_size
    raw: socket.socket | None = None
    sock: socket.socket | None = None
    started = time.monotonic()
    try:
        raw = factory(endpoint.host, endpoint.port)
        sock = raw
        if endpoint.use_tls:
            sock, _tls_ms = _wrap_tls(raw, endpoint.host, timeout)
        sock.settimeout(timeout)
        _send_request_head(
            sock,
            "POST",
            endpoint.host,
            endpoint.port,
            endpoint.up_path,
            endpoint.use_tls,
            {
                "Content-Type": "application/octet-stream",
                "Content-Length": str(size_bytes),
            },
        )
        started = time.monotonic()
        sent = 0
        while sent < size_bytes:
            piece = min(chunk_size, size_bytes - sent)
            sock.sendall(payload[:piece])
            sent += piece
        raw_head, _first_byte = _read_head(sock)
        status, headers, rest = _parse_head(raw_head)
        _read_body(sock, headers, rest, limit=64 * 1024)
        if status not in (200, 201, 202, 204):
            raise ProbeError(f"speed endpoint returned HTTP {status}")
        elapsed = max(1e-6, time.monotonic() - started)
        mbps = sent * 8.0 / elapsed / 1_000_000.0
        return SpeedResult(
            direction="upload",
            path=path,
            bytes=sent,
            seconds=round(elapsed, 3),
            mbps=round(mbps, 2),
        )
    except (ProbeError, OSError, ssl.SSLError) as exc:
        elapsed = max(1e-6, time.monotonic() - started)
        return SpeedResult(
            direction="upload",
            path=path,
            bytes=0,
            seconds=round(elapsed, 3),
            mbps=0.0,
            ok=False,
            error=str(exc),
        )
    finally:
        for item in (sock, raw):
            if item is not None:
                try:
                    item.close()
                except OSError:
                    pass


# ---------------------------------------------------------------------------
# Aggregate probe
# ---------------------------------------------------------------------------


@dataclass
class ProbeResult:
    profile: str
    transport: str
    target: str
    success: bool
    rtt_ms: float | None
    tls_ms: float | None
    download_mbps: float | None
    upload_mbps: float | None
    duration_ms: float
    targets: list[TargetProbe] = field(default_factory=list)
    speed_target: str | None = None
    download_ok: bool | None = None
    upload_ok: bool | None = None
    error: str | None = None
    expected_region: str | None = None
    observed_region: str | None = None
    geo_match: bool | None = None
    started_at: float = 0.0
    finished_at: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)


def run_probe(
    profile: ProbeProfile,
    *,
    socks_host: str = "127.0.0.1",
    socks_port: int | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    download_bytes: int | None = None,
    upload_bytes: int | None = None,
    direct: bool = False,
    transport: str | None = None,
) -> ProbeResult:
    """Run connectivity/TLS probes and optional throughput measurements."""
    started_wall = time.time()
    started = time.monotonic()
    effective_socks_port = None if direct else socks_port
    transport_label = transport or ("direct" if direct else "socks5")
    target_probes = [
        probe_target(
            url,
            socks_host=socks_host,
            socks_port=effective_socks_port,
            timeout=timeout,
        )
        for url in profile.targets
    ]
    primary = target_probes[0]
    connectivity_ok = all(item.success for item in target_probes)
    errors = [f"{item.target}: {item.error}" for item in target_probes if not item.success]

    observed_region: str | None = None
    for item in target_probes:
        loc = item.fields.get("loc")
        if loc:
            observed_region = loc.upper()
            break
    geo_match: bool | None = None
    if profile.expected_region:
        geo_match = observed_region == profile.expected_region

    download_result: SpeedResult | None = None
    upload_result: SpeedResult | None = None
    down_bytes = profile.download_bytes if download_bytes is None else int(download_bytes)
    up_bytes = profile.upload_bytes if upload_bytes is None else int(upload_bytes)
    if profile.speed_target:
        endpoint = endpoint_from_url(profile.speed_target)
        factory = (
            make_direct_factory(timeout)
            if direct
            else make_socks_factory(socks_host, int(effective_socks_port or 0), timeout)
        )
        path_name = "direct" if direct else "socks5"
        if down_bytes > 0:
            download_result = measure_download(
                factory, endpoint, down_bytes, path=path_name, timeout=max(timeout, 30.0)
            )
            if not download_result.ok:
                errors.append(f"download: {download_result.error}")
        if up_bytes > 0:
            upload_result = measure_upload(
                factory, endpoint, up_bytes, path=path_name, timeout=max(timeout, 30.0)
            )
            if not upload_result.ok:
                errors.append(f"upload: {upload_result.error}")

    speed_ok = True
    if download_result is not None:
        speed_ok = speed_ok and download_result.ok
    if upload_result is not None:
        speed_ok = speed_ok and upload_result.ok

    finished = time.monotonic()
    return ProbeResult(
        profile=profile.name,
        transport=transport_label,
        target=primary.target,
        success=bool(connectivity_ok and speed_ok),
        rtt_ms=primary.rtt_ms,
        tls_ms=primary.tls_ms,
        download_mbps=download_result.mbps if download_result is not None else None,
        upload_mbps=upload_result.mbps if upload_result is not None else None,
        duration_ms=round((finished - started) * 1000.0, 2),
        targets=target_probes,
        speed_target=profile.speed_target,
        download_ok=download_result.ok if download_result is not None else None,
        upload_ok=upload_result.ok if upload_result is not None else None,
        error="; ".join(errors) if errors else None,
        expected_region=profile.expected_region,
        observed_region=observed_region,
        geo_match=geo_match,
        started_at=started_wall,
        finished_at=time.time(),
    )


def format_result_line(result: ProbeResult) -> str:
    """Compact one-line summary for logs."""
    def fmt(value: float | None, unit: str) -> str:
        return "n/a" if value is None else f"{value:.1f}{unit}"

    status = "ok" if result.success else "FAIL"
    return (
        f"profile={result.profile} transport={result.transport} target={result.target} "
        f"status={status} rtt={fmt(result.rtt_ms, 'ms')} tls={fmt(result.tls_ms, 'ms')} "
        f"down={fmt(result.download_mbps, 'Mbps')} up={fmt(result.upload_mbps, 'Mbps')}"
        + (f" error={result.error}" if result.error else "")
    )
