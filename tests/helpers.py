"""Local test servers shared by the EgressPulse test-suite.

Everything binds to 127.0.0.1 on an ephemeral port, so tests never touch the
network and never conflict with each other.
"""

from __future__ import annotations

import select
import socket
import struct
import threading
from typing import Any
from urllib.parse import parse_qs, urlsplit

TRACE_BODY = "fl=1\nip=203.0.113.7\nloc=GB\ncolo=LHR\n"


def _recv_exact(conn: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = conn.recv(size - len(data))
        if not chunk:
            raise ConnectionError("connection closed")
        data.extend(chunk)
    return bytes(data)


class RelaySocksServer(threading.Thread):
    """Minimal SOCKS5 CONNECT server relaying to real loopback targets."""

    def __init__(self, reply: int = 0) -> None:
        super().__init__(daemon=True)
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(64)
        self.listener.settimeout(0.2)
        self.port = self.listener.getsockname()[1]
        self._stop_event = threading.Event()
        self.reply = reply
        self.connections = 0
        self.errors: list[Exception] = []

    def run(self) -> None:
        while not self._stop_event.is_set():
            try:
                conn, _ = self.listener.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()
        try:
            self.listener.close()
        except OSError:
            pass

    def stop(self) -> None:
        self._stop_event.set()
        try:
            self.listener.close()
        except OSError:
            pass
        self.join(timeout=3.0)

    def _serve(self, conn: socket.socket) -> None:
        target: socket.socket | None = None
        try:
            conn.settimeout(5.0)
            ver, nmethods = _recv_exact(conn, 2)
            if ver != 5:
                return
            _recv_exact(conn, nmethods)
            conn.sendall(b"\x05\x00")
            ver, cmd, _rsv, atyp = _recv_exact(conn, 4)
            if ver != 5:
                return
            if atyp == 1:
                host = socket.inet_ntoa(_recv_exact(conn, 4))
            elif atyp == 4:
                host = socket.inet_ntop(socket.AF_INET6, _recv_exact(conn, 16))
            elif atyp == 3:
                length = _recv_exact(conn, 1)[0]
                host = _recv_exact(conn, length).decode("idna")
            else:
                conn.sendall(b"\x05\x08\x00\x01" + b"\x00" * 6)
                return
            port = struct.unpack(">H", _recv_exact(conn, 2))[0]
            if self.reply:
                conn.sendall(b"\x05" + bytes([self.reply]) + b"\x00\x01" + b"\x00" * 6)
                return
            if cmd != 1:
                conn.sendall(b"\x05\x07\x00\x01" + b"\x00" * 6)
                return
            try:
                target = socket.create_connection((host, port), timeout=5.0)
            except OSError:
                conn.sendall(b"\x05\x05\x00\x01" + b"\x00" * 6)
                return
            self.connections += 1
            conn.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01" + struct.pack(">H", 0))
            self._relay(conn, target)
        except (OSError, ConnectionError) as exc:
            self.errors.append(exc)
        finally:
            for sock in (target, conn):
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass

    def _relay(self, client: socket.socket, target: socket.socket) -> None:
        client.setblocking(False)
        target.setblocking(False)
        sockets = [client, target]
        while not self._stop_event.is_set():
            try:
                readable, _, _ = select.select(sockets, [], [], 0.2)
            except (OSError, ValueError):
                return
            for sock in readable:
                try:
                    data = sock.recv(65536)
                except (BlockingIOError, InterruptedError):
                    continue
                except OSError:
                    return
                if not data:
                    return
                peer = target if sock is client else client
                try:
                    peer.sendall(data)
                except (BlockingIOError, InterruptedError):
                    # Minimal relay: retry blocking send for the remainder.
                    try:
                        peer.setblocking(True)
                        peer.sendall(data)
                        peer.setblocking(False)
                    except OSError:
                        return
                except OSError:
                    return


class HttpOrigin(threading.Thread):
    """Tiny HTTP/1.1 origin with trace, download, upload and echo endpoints."""

    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(64)
        self.listener.settimeout(0.2)
        self.port = self.listener.getsockname()[1]
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def run(self) -> None:
        while not self._stop_event.is_set():
            try:
                conn, _ = self.listener.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()
        try:
            self.listener.close()
        except OSError:
            pass

    def stop(self) -> None:
        self._stop_event.set()
        try:
            self.listener.close()
        except OSError:
            pass
        self.join(timeout=3.0)

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self.requests)

    def _serve(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(10.0)
            buf = bytearray()
            while b"\r\n\r\n" not in buf:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                buf.extend(chunk)
            head, _, rest = bytes(buf).partition(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            parts = lines[0].split(" ", 2)
            if len(parts) < 2:
                return
            method, target = parts[0], parts[1]
            headers: dict[str, str] = {}
            for line in lines[1:]:
                name, sep, value = line.partition(":")
                if sep:
                    headers[name.strip().lower()] = value.strip()
            body = bytearray(rest)
            if "chunked" in headers.get("transfer-encoding", "").lower():
                body = bytearray(self._read_chunked(conn, rest))
            elif "content-length" in headers:
                need = int(headers["content-length"])
                while len(body) < need:
                    chunk = conn.recv(min(65536, need - len(body)))
                    if not chunk:
                        break
                    body.extend(chunk)
                body = body[:need]

            parsed = urlsplit(target)
            path = parsed.path
            query = parse_qs(parsed.query)
            with self._lock:
                self.requests.append(
                    {
                        "method": method,
                        "target": target,
                        "path": path,
                        "headers": headers,
                        "body": bytes(body),
                    }
                )

            if path.startswith("/trace") or path.startswith("/cdn-cgi/trace"):
                self._respond(conn, 200, TRACE_BODY.encode("utf-8"))
            elif path == "/chunked-trace":
                self._respond_chunked(conn, 200, [TRACE_BODY[:10].encode(), TRACE_BODY[10:].encode()])
            elif path == "/__down":
                size = int(query.get("bytes", ["1024"])[0])
                size = max(0, min(size, 8 * 1024 * 1024))
                self._respond(conn, 200, b"x" * size, content_type="application/octet-stream")
            elif path == "/__up":
                self._respond(conn, 200, b"ok\n")
            elif path == "/echo":
                self._respond(conn, 200, bytes(body), content_type="application/octet-stream")
            elif path.startswith("/status/"):
                code = int(path.rsplit("/", 1)[1])
                self._respond(conn, code, b"status\n")
            else:
                self._respond(conn, 200, b"hello from origin\n")
        except (OSError, ValueError, ConnectionError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    @staticmethod
    def _read_chunked(conn: socket.socket, initial: bytes) -> bytes:
        buffer = bytearray(initial)
        body = bytearray()

        def fill(minimum: int = 1) -> None:
            while len(buffer) < minimum:
                chunk = conn.recv(65536)
                if not chunk:
                    raise ConnectionError("closed inside chunked body")
                buffer.extend(chunk)

        while True:
            while b"\r\n" not in buffer:
                fill(len(buffer) + 1)
            index = buffer.find(b"\r\n")
            line = bytes(buffer[:index])
            del buffer[: index + 2]
            size = int(line.split(b";", 1)[0].strip() or b"0", 16)
            if size == 0:
                while len(buffer) < 2:
                    fill(len(buffer) + 1)
                break
            fill(size + 2)
            body.extend(buffer[:size])
            del buffer[: size + 2]
        return bytes(body)

    @staticmethod
    def _respond(
        conn: socket.socket,
        status: int,
        body: bytes,
        *,
        content_type: str = "text/plain; charset=utf-8",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        head = [
            f"HTTP/1.1 {status} OK",
            f"Content-Type: {content_type}",
            f"Content-Length: {len(body)}",
            "Connection: close",
        ]
        for name, value in (extra_headers or {}).items():
            head.append(f"{name}: {value}")
        conn.sendall(("\r\n".join(head) + "\r\n\r\n").encode("latin-1") + body)

    @staticmethod
    def _respond_chunked(conn: socket.socket, status: int, chunks: list[bytes]) -> None:
        head = (
            f"HTTP/1.1 {status} OK\r\n"
            "Content-Type: text/plain; charset=utf-8\r\n"
            "Transfer-Encoding: chunked\r\n"
            "Connection: close\r\n\r\n"
        ).encode("latin-1")
        payload = bytearray(head)
        for chunk in chunks:
            payload.extend(f"{len(chunk):x}\r\n".encode("ascii"))
            payload.extend(chunk)
            payload.extend(b"\r\n")
        payload.extend(b"0\r\n\r\n")
        conn.sendall(bytes(payload))


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
