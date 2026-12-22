"""SOCKS5 client, port helpers and trace probe over SOCKS5."""

from __future__ import annotations

import ipaddress
import socket
import ssl
import struct
import time
from dataclasses import dataclass

from .constants import TRACE_HOST, TRACE_PATH

USER_AGENT = "EgressPulse/1.0"


class ProbeError(RuntimeError):
    """A network probe or transport operation failed."""


# ---------------------------------------------------------------------------
# Port helpers
# ---------------------------------------------------------------------------


def is_port_open(host: str, port: int, timeout: float = 0.6) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def is_port_free(host: str, port: int) -> bool:
    """Return True when nothing currently owns host:port."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        sock.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def find_free_port(host: str = "127.0.0.1", start: int = 1819) -> int:
    for port in range(max(1, start), 65536):
        if is_port_free(host, port):
            return port
    raise ProbeError("no free local port found")


def format_address(host: str, port: int) -> str:
    if ":" in host and not host.startswith("["):
        return f"[{host}]:{port}"
    return f"{host}:{port}"


# ---------------------------------------------------------------------------
# SOCKS5 client (RFC 1928, no authentication)
# ---------------------------------------------------------------------------

_SOCKS_REPLY_MESSAGES = {
    1: "general SOCKS server failure",
    2: "connection not allowed by ruleset",
    3: "network unreachable",
    4: "host unreachable",
    5: "connection refused",
    6: "TTL expired",
    7: "command not supported",
    8: "address type not supported",
}

# Read exactly ``size`` bytes from a TCP stream. SOCKS5 replies may arrive in
# several segments, so a single recv() is not enough.
def _recv_exact(sock: socket.socket, size: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < size:
        data = sock.recv(size - len(chunks))
        if not data:
            raise ProbeError("SOCKS5 proxy closed the connection")
        chunks.extend(data)
    return bytes(chunks)


def socks5_connect(
    proxy_host: str,
    proxy_port: int,
    target_host: str,
    target_port: int,
    timeout: float = 12.0,
) -> socket.socket:
    """Open a TCP connection to target_host:target_port through SOCKS5.

    Domain names are sent as ATYP=DOMAINNAME so DNS is resolved by the
    upstream transport, not locally.
    """
    sock = socket.create_connection((proxy_host, proxy_port), timeout=timeout)
    sock.settimeout(timeout)
    try:
        sock.sendall(b"\x05\x01\x00")
        ver, method = _recv_exact(sock, 2)
        if ver != 5:
            raise ProbeError("port is open but the peer is not a SOCKS5 proxy")
        if method != 0:
            raise ProbeError("SOCKS5 proxy requires authentication")
        # Greeting sent: SOCKS5 version, one supported method (no auth).
        # The reply is two bytes: version and selected method. A different
        # version means the peer is not a SOCKS5 endpoint; a non-zero method
        # means the endpoint requires authentication.
        try:
            ip = ipaddress.ip_address(target_host)
            if ip.version == 4:
                address = b"\x01" + ip.packed
            else:
                address = b"\x04" + ip.packed
        except ValueError:
            try:
                encoded = target_host.encode("idna")
            except UnicodeError as exc:
                raise ProbeError("invalid domain name for SOCKS5") from exc
            if not encoded or len(encoded) > 255:
                raise ProbeError("domain name is too long for SOCKS5") from None
            address = b"\x03" + bytes([len(encoded)]) + encoded
            # Address encoding: 4 bytes for IPv4, 16 for IPv6, otherwise a
            # length-prefixed domain name so the protocol knows where the
            # address ends and the port begins.

        sock.sendall(b"\x05\x01\x00" + address + struct.pack(">H", target_port))
        ver, reply, _reserved, atyp = _recv_exact(sock, 4)
        if ver != 5:
            raise ProbeError("malformed SOCKS5 reply")
        if reply != 0:
            detail = _SOCKS_REPLY_MESSAGES.get(reply, f"code {reply}")
            raise ProbeError(f"SOCKS5 proxy could not connect: {detail}")

        if atyp == 1:
            _recv_exact(sock, 4 + 2)
        elif atyp == 4:
            _recv_exact(sock, 16 + 2)
        elif atyp == 3:
            length = _recv_exact(sock, 1)[0]
            _recv_exact(sock, length + 2)
        else:
            raise ProbeError("unknown address type in SOCKS5 reply")
        return sock
    except ProbeError:
        sock.close()
        raise
    except TimeoutError as exc:
        sock.close()
        raise ProbeError("timed out during the SOCKS5 handshake") from exc
    except OSError as exc:
        sock.close()
        raise ProbeError(f"SOCKS5 handshake failed: {exc}") from exc
    except Exception:
        sock.close()
        raise


def looks_like_socks5(host: str, port: int, timeout: float = 1.5) -> bool:
    """Cheap greeting used to tell a SOCKS5 listener from other services."""
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(b"\x05\x01\x00")
            reply = sock.recv(2)
            return len(reply) == 2 and reply[0] == 5 and reply[1] in (0, 1, 2, 0xFF)
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Trace probe through SOCKS5
# ---------------------------------------------------------------------------


@dataclass
class TraceResult:
    ip: str
    loc: str
    colo: str
    elapsed_ms: int
    fields: dict[str, str]
    connect_ms: int = 0
    tls_ms: int = 0
    ttfb_ms: int = 0

    @property
    def country(self) -> str:
        return self.loc or "??"

    def timing_text(self) -> str:
        return (
            f"SOCKS {self.connect_ms} ms, TLS {self.tls_ms} ms, "
            f"first byte {self.ttfb_ms} ms"
        )


def parse_trace_text(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key:
            fields[key] = value.strip()
    if not fields.get("ip"):
        raise ProbeError("trace response does not contain an ip field")
    return fields


def _decode_chunked(body: bytes) -> bytes:
    result = bytearray()
    pos = 0
    length = len(body)
    while pos < length:
        line_end = body.find(b"\r\n", pos)
        if line_end < 0:
            raise ProbeError("malformed chunked response")
        size_part = body[pos:line_end].split(b";", 1)[0].strip()
        try:
            size = int(size_part, 16)
        except ValueError as exc:
            raise ProbeError("malformed chunked response") from exc
        pos = line_end + 2
        if size == 0:
            break
        if pos + size > length:
            raise ProbeError("truncated chunked response")
        result.extend(body[pos : pos + size])
        pos += size + 2
    return bytes(result)


def parse_trace_http_response(response: bytes) -> dict[str, str]:
    header_blob, separator, body = response.partition(b"\r\n\r\n")
    if not separator:
        raise ProbeError("incomplete HTTP response")
    header_lines = header_blob.split(b"\r\n")
    status_line = header_lines[0].decode("latin-1", "replace")
    parts = status_line.split()
    if len(parts) < 2 or not parts[0].startswith("HTTP/"):
        raise ProbeError("malformed HTTP response")
    try:
        status = int(parts[1])
    except ValueError as exc:
        raise ProbeError("malformed HTTP status") from exc
    if status != 200:
        raise ProbeError(f"probe request returned HTTP {status}")

    headers: dict[str, str] = {}
    for raw_line in header_lines[1:]:
        if b":" not in raw_line:
            continue
        name, value = raw_line.split(b":", 1)
        headers[name.decode("latin-1").strip().lower()] = value.decode(
            "latin-1"
        ).strip()

    if "chunked" in headers.get("transfer-encoding", "").lower():
        body = _decode_chunked(body)
    return parse_trace_text(body.decode("utf-8", "replace"))


def trace_via_socks(
    proxy_host: str,
    proxy_port: int,
    timeout: float = 12.0,
    *,
    host: str = TRACE_HOST,
    path: str = TRACE_PATH,
) -> TraceResult:
    """Fetch the trace endpoint through the SOCKS5 transport."""
    started = time.monotonic()
    tls: ssl.SSLSocket | None = None
    socks_ready: float | None = None
    tls_ready: float | None = None
    first_byte: float | None = None
    try:
        sock = socks5_connect(proxy_host, proxy_port, host, 443, timeout=timeout)
        socks_ready = time.monotonic()
        context = ssl.create_default_context()
        try:
            tls = context.wrap_socket(sock, server_hostname=host)
        except Exception:
            sock.close()
            raise
        tls_ready = time.monotonic()
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            f"User-Agent: {USER_AGENT}\r\n"
            "Accept: text/plain\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        tls.sendall(request)

        deadline = time.monotonic() + timeout
        chunks: list[bytes] = []
        total = 0
        while total < 128 * 1024:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("timed out")
            tls.settimeout(remaining)
            data = tls.recv(16384)
            if not data:
                break
            if first_byte is None:
                first_byte = time.monotonic()
            chunks.append(data)
            total += len(data)
        response = b"".join(chunks)
    except ProbeError:
        raise
    except ssl.SSLCertVerificationError as exc:
        raise ProbeError(f"TLS certificate verification failed: {exc}") from exc
    except TimeoutError as exc:
        raise ProbeError("timed out while probing the transport") from exc
    except ssl.SSLError as exc:
        raise ProbeError(f"TLS error through the transport: {exc}") from exc
    except OSError as exc:
        raise ProbeError(f"network error while probing the transport: {exc}") from exc
    finally:
        try:
            if tls is not None:
                tls.close()
        except OSError:
            pass

    fields = parse_trace_http_response(response)
    finished = time.monotonic()
    elapsed_ms = max(1, int((finished - started) * 1000))
    connect_ms = (
        max(0, int((socks_ready - started) * 1000)) if socks_ready is not None else 0
    )
    tls_ms = (
        max(0, int((tls_ready - socks_ready) * 1000))
        if tls_ready is not None and socks_ready is not None
        else 0
    )
    ttfb_ms = (
        max(0, int((first_byte - tls_ready) * 1000))
        if first_byte is not None and tls_ready is not None
        else 0
    )
    return TraceResult(
        ip=fields.get("ip", ""),
        loc=fields.get("loc", ""),
        colo=fields.get("colo", ""),
        elapsed_ms=elapsed_ms,
        fields=fields,
        connect_ms=connect_ms,
        tls_ms=tls_ms,
        ttfb_ms=ttfb_ms,
    )
