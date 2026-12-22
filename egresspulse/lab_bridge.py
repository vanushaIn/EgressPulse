"""Opt-in lab component: a loopback HTTP bridge in front of the SOCKS5 endpoint.

The bridge exists only to compare a browser-style HTTP path with the native
SOCKS5 probe path in controlled lab tests. It is disabled by default and is
never started by the agent unless ``--lab-bridge`` is given explicitly.

It listens on loopback and speaks plain HTTP/1.1:

* ``CONNECT host:port`` opens the target through the SOCKS5 endpoint and then
  relays bytes in both directions;
* absolute-form HTTP requests are rewritten to origin-form and streamed
  through untouched, so ``Content-Length`` and ``Transfer-Encoding: chunked``
  both work.

Each connection has two pumps that stream chunks without buffering whole
bodies. An idle connection is closed after ``idle_timeout`` seconds.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import socket
import struct
import threading
import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .constants import (
    BRIDGE_CHUNK_SIZE,
    BRIDGE_DEFAULT_SOCK_BUF,
    BRIDGE_IDLE_TIMEOUT_DEFAULT,
    BRIDGE_MAX_SOCK_BUF,
    BRIDGE_MIN_SOCK_BUF,
)
from .socks import ProbeError, format_address

STREAM_LIMIT = 512 * 1024

SUPPORTED_METHODS = frozenset({"GET", "POST", "PUT", "HEAD", "OPTIONS", "DELETE", "PATCH"})

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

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

_CONNECT_OK = (
    b"HTTP/1.1 200 Connection Established\r\n"
    b"Proxy-Agent: EgressPulse-LabBridge\r\n\r\n"
)


class _IdleTimeout(Exception):
    """Internal: a relay connection was idle for too long."""


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, int(value)))


class LabBridge:
    """Asyncio HTTP bridge (CONNECT + absolute-form HTTP) over SOCKS5."""

    MAX_HEAD = 64 * 1024

    def __init__(
        self,
        socks_host: str,
        socks_port: int,
        logger: Any,
        listen_host: str = "127.0.0.1",
        listen_port: int = 0,
        connect_timeout: float = 12.0,
        idle_timeout: float = BRIDGE_IDLE_TIMEOUT_DEFAULT,
        chunk_size: int = BRIDGE_CHUNK_SIZE,
        sock_buf: int = BRIDGE_DEFAULT_SOCK_BUF,
        head_timeout: float = 30.0,
    ) -> None:
        if str(listen_host) not in _LOOPBACK_HOSTS:
            raise ValueError("lab bridge may only listen on a loopback address")
        self.socks_host = socks_host
        self.socks_port = int(socks_port)
        self.log = logger
        self.listen_host = str(listen_host)
        self.listen_port = int(listen_port)
        self.connect_timeout = max(0.5, float(connect_timeout))
        self.idle_timeout = max(0.5, float(idle_timeout))
        self.chunk_size = _clamp(chunk_size, 32 * 1024, 64 * 1024)
        self.sock_buf = _clamp(sock_buf, BRIDGE_MIN_SOCK_BUF, BRIDGE_MAX_SOCK_BUF)
        self.head_timeout = max(1.0, float(head_timeout))

        self._port = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._server: asyncio.AbstractServer | None = None
        self._listening_sock: socket.socket | None = None
        self._ready = threading.Event()
        self._start_error: BaseException | None = None
        self._stop_requested_event = threading.Event()
        self._client_tasks: set[asyncio.Task[Any]] = set()

        self._metrics_lock = threading.Lock()
        self._started_at = time.monotonic()
        self._last_activity = self._started_at
        self._active_connections = 0
        self._total_connections = 0
        self._tx_bytes = 0
        self._rx_bytes = 0
        self._errors = 0

    @property
    def port(self) -> int:
        return self._port

    @property
    def address(self) -> str:
        return format_address(self.listen_host, self._port) if self._port else ""

    # -- metrics -------------------------------------------------------------

    @property
    def active_connections(self) -> int:
        with self._metrics_lock:
            return self._active_connections

    @property
    def total_connections(self) -> int:
        with self._metrics_lock:
            return self._total_connections

    @property
    def tx_bytes(self) -> int:
        with self._metrics_lock:
            return self._tx_bytes

    @property
    def rx_bytes(self) -> int:
        with self._metrics_lock:
            return self._rx_bytes

    @property
    def errors(self) -> int:
        with self._metrics_lock:
            return self._errors

    def metrics(self) -> dict[str, Any]:
        """Consistent snapshot of bridge counters and average speeds."""
        now = time.monotonic()
        with self._metrics_lock:
            elapsed = max(0.001, now - self._started_at)
            tx = self._tx_bytes
            rx = self._rx_bytes
            return {
                "active_connections": self._active_connections,
                "total_connections": self._total_connections,
                "tx_bytes": tx,
                "rx_bytes": rx,
                "errors": self._errors,
                "elapsed_s": round(elapsed, 3),
                "avg_upload_mbps": round(tx * 8.0 / elapsed / 1_000_000, 3),
                "avg_download_mbps": round(rx * 8.0 / elapsed / 1_000_000, 3),
                "idle_timeout": self.idle_timeout,
                "chunk_size": self.chunk_size,
                "sock_buf": self.sock_buf,
                "under_load": self._active_connections > 0
                and (now - self._last_activity) <= 2.0,
            }

    def is_under_load(self, idle_window: float = 2.0) -> bool:
        """True while at least one connection is actively moving bytes."""
        now = time.monotonic()
        with self._metrics_lock:
            return (
                self._active_connections > 0
                and (now - self._last_activity) <= max(0.0, float(idle_window))
            )

    def _conn_opened(self) -> None:
        now = time.monotonic()
        with self._metrics_lock:
            self._active_connections += 1
            self._total_connections += 1
            self._last_activity = now

    def _conn_closed(self) -> None:
        with self._metrics_lock:
            self._active_connections = max(0, self._active_connections - 1)

    def _count(self, direction: str, size: int) -> None:
        now = time.monotonic()
        with self._metrics_lock:
            if direction == "tx":
                self._tx_bytes += size
            else:
                self._rx_bytes += size
            self._last_activity = now

    def _count_error(self) -> None:
        with self._metrics_lock:
            self._errors += 1

    def _stopping(self) -> bool:
        return self._stop_requested_event.is_set()

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> int:
        if self._thread is not None:
            return self._port

        family = socket.AF_INET6 if ":" in self.listen_host else socket.AF_INET
        listener = socket.socket(family, socket.SOCK_STREAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                try:
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                except OSError:
                    pass
            listener.bind((self.listen_host, self.listen_port))
            listener.listen(256)
            listener.setblocking(False)
        except OSError:
            listener.close()
            raise

        self._port = int(listener.getsockname()[1])
        self._listening_sock = listener
        self._stop_requested_event.clear()
        self._ready.clear()
        self._start_error = None
        self._metrics_lock = threading.Lock()
        self._started_at = time.monotonic()
        self._last_activity = self._started_at
        self._active_connections = 0
        self._total_connections = 0
        self._tx_bytes = 0
        self._rx_bytes = 0
        self._errors = 0

        self._thread = threading.Thread(
            target=self._run_loop, args=(listener,), name="egresspulse-lab-bridge", daemon=True
        )
        self._thread.start()
        if not self._ready.wait(timeout=6.0):
            self.stop()
            raise OSError("lab bridge did not start within 6 s")
        if self._start_error is not None:
            error = self._start_error
            self.stop()
            raise error
        self.log.info(
            "Lab bridge listening on %s -> SOCKS5 %s (idle timeout %.0f s, chunk %d KiB, socket buffer %d KiB)",
            format_address(self.listen_host, self._port),
            format_address(self.socks_host, self.socks_port),
            self.idle_timeout,
            self.chunk_size // 1024,
            self.sock_buf // 1024,
        )
        return self._port

    def stop(self) -> None:
        was_running = self._thread is not None or self._port != 0
        if was_running and self._port:
            snap = self.metrics()
            self.log.info(
                "Lab bridge stopped: %s (connections %d, tx %.2f MiB, rx %.2f MiB, errors %d)",
                format_address(self.listen_host, self._port),
                snap["total_connections"],
                snap["tx_bytes"] / 1_048_576,
                snap["rx_bytes"] / 1_048_576,
                snap["errors"],
            )
        self._stop_requested_event.set()
        loop = self._loop
        thread = self._thread
        if loop is not None and loop.is_running():
            self._shutdown_loop(loop)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        sock = self._listening_sock
        self._listening_sock = None
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.close()
        self._thread = None
        self._loop = None
        self._server = None
        self._port = 0

    def _shutdown_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        async def _shutdown() -> None:
            server = self._server
            if server is not None:
                server.close()
            current = asyncio.current_task()
            tasks = [
                task
                for task in list(self._client_tasks)
                if task is not current and not task.done()
            ]
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            if server is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(server.wait_closed(), timeout=1.5)

        async def _shutdown_and_stop() -> None:
            with contextlib.suppress(BaseException):
                await _shutdown()
            loop.stop()

        try:
            asyncio.run_coroutine_threadsafe(_shutdown_and_stop(), loop)
        except RuntimeError:
            pass
        deadline = time.monotonic() + 3.5
        while time.monotonic() < deadline:
            thread = self._thread
            if thread is None or not thread.is_alive():
                return
            time.sleep(0.02)
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(loop.stop)

    # -- event loop thread ---------------------------------------------------

    def _run_loop(self, listener: socket.socket) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            server = loop.run_until_complete(
                asyncio.start_server(self._handle_client, sock=listener, limit=STREAM_LIMIT)
            )
        except BaseException as exc:  # pragma: no cover - startup failure path
            self._start_error = exc
            self._ready.set()
            with contextlib.suppress(OSError):
                listener.close()
            with contextlib.suppress(Exception):
                loop.close()
            return
        self._server = server
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            try:
                pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                with contextlib.suppress(Exception):
                    server.close()
            finally:
                with contextlib.suppress(Exception):
                    loop.close()

    # -- accept / handle -----------------------------------------------------

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._client_tasks.add(task)
        self._conn_opened()
        client_sock = writer.get_extra_info("socket")
        self._tune_socket(client_sock)
        upstream_writer: asyncio.StreamWriter | None = None
        established = False
        try:
            head, rest = await self._read_head_async(reader, writer)
            if head is None:
                return
            method, target, headers = self._parse_head(head)
            if method is None:
                await self._send_error_async(writer, 400, "Bad Request")
                return
            method_upper = method.upper()

            if method_upper == "CONNECT":
                host, port = self._parse_authority(target)
                if host is None:
                    await self._send_error_async(writer, 400, "Bad CONNECT target")
                    return
                self.log.debug("lab bridge: CONNECT %s", format_address(host, port))
                try:
                    up_reader, upstream_writer = await self._connect_upstream(host, port)
                except ProbeError as exc:
                    self.log.debug("lab bridge: SOCKS5 error: %s", exc)
                    await self._send_error_async(writer, 502, f"SOCKS5: {exc}")
                    return
                await self._write(writer, _CONNECT_OK)
                established = True
                if rest:
                    await self._write(upstream_writer, rest)
                    self._count("tx", len(rest))
                await self._relay(reader, writer, up_reader, upstream_writer)
                return

            if method_upper not in SUPPORTED_METHODS:
                await self._send_error_async(writer, 405, "Method Not Allowed")
                return

            parts = urlsplit(target)
            if parts.scheme.lower() != "http" or not parts.hostname:
                await self._send_error_async(
                    writer, 400, "Only absolute http:// URLs or CONNECT are supported"
                )
                return
            host = parts.hostname
            port = parts.port or 80
            path = urlunsplit(("", "", parts.path or "/", parts.query, ""))
            self.log.debug("lab bridge: %s %s", method_upper, format_address(host, port))
            try:
                up_reader, upstream_writer = await self._connect_upstream(host, port)
            except ProbeError as exc:
                self.log.debug("lab bridge: SOCKS5 error: %s", exc)
                await self._send_error_async(writer, 502, f"SOCKS5: {exc}")
                return
            request = self._build_request(method_upper, host, path, headers)
            await self._write(upstream_writer, request)
            self._count("tx", len(request))
            if rest:
                await self._write(upstream_writer, rest)
                self._count("tx", len(rest))
            await self._relay(
                reader, writer, up_reader, upstream_writer, close_on_upstream_eof=True
            )
        except _IdleTimeout:
            self.log.debug(
                "lab bridge: connection closed after idle timeout (%.0f s)", self.idle_timeout
            )
        except asyncio.CancelledError:
            raise
        except ProbeError as exc:
            self.log.debug("lab bridge: SOCKS5 error: %s", exc)
            if not established and not self._stopping():
                await self._safe_error_async(writer, 502, f"SOCKS5: {exc}")
        except OSError as exc:
            benign = isinstance(
                exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)
            )
            if not benign and not self._stopping():
                self.log.debug("lab bridge: network error: %s", exc)
                self._count_error()
            if not established and not self._stopping():
                await self._safe_error_async(writer, 502, "Upstream connection failed")
        except Exception as exc:  # pragma: no cover - defensive
            self.log.debug("lab bridge: internal error: %s", exc)
            if not self._stopping():
                self._count_error()
        finally:
            if task is not None:
                self._client_tasks.discard(task)
            await self._close_writer(upstream_writer)
            self._conn_closed()
            await self._close_writer(writer)

    # -- socket tuning -------------------------------------------------------

    def _tune_socket(self, sock: socket.socket | None) -> None:
        """Request 256 KiB-1 MiB socket buffers; silently keep defaults if refused."""
        if sock is None:
            return
        for option in (socket.SO_RCVBUF, socket.SO_SNDBUF):
            for size in (self.sock_buf, BRIDGE_MIN_SOCK_BUF):
                try:
                    sock.setsockopt(socket.SOL_SOCKET, option, int(size))
                    break
                except OSError:
                    continue

    # -- upstream SOCKS5 connection -----------------------------------------

    async def _connect_upstream(
        self, host: str, port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        try:
            return await asyncio.wait_for(
                self._socks_connect_stream(host, port), timeout=self.connect_timeout
            )
        except TimeoutError as exc:
            raise ProbeError("timed out connecting to the SOCKS5 endpoint") from exc

    async def _socks_connect_stream(
        self, host: str, port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        loop = asyncio.get_running_loop()
        family = socket.AF_INET6 if ":" in self.socks_host else socket.AF_INET
        try:
            sock = socket.socket(family, socket.SOCK_STREAM)
        except OSError as exc:
            raise ProbeError(f"could not create socket: {exc}") from exc
        self._tune_socket(sock)
        sock.setblocking(False)
        try:
            try:
                await loop.sock_connect(sock, (self.socks_host, int(self.socks_port)))
            except OSError as exc:
                raise ProbeError(f"could not connect to the SOCKS5 endpoint: {exc}") from exc

            async def recv_exact(size: int) -> bytes:
                chunks = bytearray()
                while len(chunks) < size:
                    data = await loop.sock_recv(sock, size - len(chunks))
                    if not data:
                        raise ProbeError("SOCKS5 endpoint closed the connection")
                    chunks.extend(data)
                return bytes(chunks)

            try:
                await loop.sock_sendall(sock, b"\x05\x01\x00")
                ver, method = await recv_exact(2)
                if ver != 5:
                    raise ProbeError("port is open but the peer is not a SOCKS5 endpoint")
                if method != 0:
                    raise ProbeError("SOCKS5 endpoint requires authentication")

                try:
                    ip = ipaddress.ip_address(host)
                    if ip.version == 4:
                        address = b"\x01" + ip.packed
                    else:
                        address = b"\x04" + ip.packed
                except ValueError:
                    try:
                        encoded = host.encode("idna")
                    except UnicodeError as exc:
                        raise ProbeError("invalid domain name for SOCKS5") from exc
                    if not encoded or len(encoded) > 255:
                        raise ProbeError("domain name is too long for SOCKS5") from None
                    address = b"\x03" + bytes([len(encoded)]) + encoded

                await loop.sock_sendall(
                    sock, b"\x05\x01\x00" + address + struct.pack(">H", int(port))
                )
                ver, reply, _reserved, atyp = await recv_exact(4)
                if ver != 5:
                    raise ProbeError("malformed SOCKS5 reply")
                if reply != 0:
                    detail = _SOCKS_REPLY_MESSAGES.get(reply, f"code {reply}")
                    raise ProbeError(f"SOCKS5 endpoint could not connect: {detail}")
                if atyp == 1:
                    await recv_exact(4 + 2)
                elif atyp == 4:
                    await recv_exact(16 + 2)
                elif atyp == 3:
                    length = (await recv_exact(1))[0]
                    await recv_exact(length + 2)
                else:
                    raise ProbeError("unknown address type in SOCKS5 reply")
            except ProbeError:
                raise
            except OSError as exc:
                raise ProbeError(f"SOCKS5 network error: {exc}") from exc

            return await asyncio.open_connection(sock=sock, limit=STREAM_LIMIT)
        except BaseException:
            with contextlib.suppress(OSError):
                sock.close()
            raise

    # -- relay ---------------------------------------------------------------

    async def _relay(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        up_reader: asyncio.StreamReader,
        up_writer: asyncio.StreamWriter,
        *,
        close_on_upstream_eof: bool = False,
    ) -> None:
        last_activity = [time.monotonic()]

        async def pump(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter, direction: str
        ) -> None:
            while True:
                read_task = asyncio.ensure_future(reader.read(self.chunk_size))
                try:
                    while True:
                        done, _ = await asyncio.wait({read_task}, timeout=0.5)
                        if read_task in done:
                            break
                        if self._stopping():
                            read_task.cancel()
                            await asyncio.gather(read_task, return_exceptions=True)
                            return
                        if time.monotonic() - last_activity[0] >= self.idle_timeout:
                            raise _IdleTimeout()
                except BaseException:
                    if not read_task.done():
                        read_task.cancel()
                    await asyncio.gather(read_task, return_exceptions=True)
                    raise
                data = read_task.result()
                if not data:
                    if not (close_on_upstream_eof and direction == "rx"):
                        with contextlib.suppress(OSError, RuntimeError):
                            if writer.can_write_eof():
                                writer.write_eof()
                    return
                last_activity[0] = time.monotonic()
                self._count(direction, len(data))
                writer.write(data)
                await writer.drain()

        tx_task = asyncio.create_task(pump(client_reader, up_writer, "tx"))
        rx_task = asyncio.create_task(pump(up_reader, client_writer, "rx"))
        tasks = {tx_task, rx_task}
        try:
            pending: set[asyncio.Task[Any]] = set(tasks)
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for finished in done:
                    exc = finished.exception()
                    if exc is not None:
                        raise exc
                if close_on_upstream_eof and rx_task in done:
                    return
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    # -- protocol helpers ----------------------------------------------------

    async def _read_head_async(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> tuple[bytes | None, bytes]:
        data = bytearray()
        deadline = time.monotonic() + self.head_timeout
        while b"\r\n\r\n" not in data:
            if len(data) > self.MAX_HEAD:
                await self._send_error_async(writer, 431, "Request header too large")
                return None, b""
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                await self._send_error_async(writer, 408, "Request timeout")
                return None, b""
            try:
                chunk = await asyncio.wait_for(reader.read(8192), timeout=remaining)
            except TimeoutError:
                await self._send_error_async(writer, 408, "Request timeout")
                return None, b""
            if not chunk:
                return None, b""
            data.extend(chunk)
        head, _separator, rest = data.partition(b"\r\n\r\n")
        return bytes(head), bytes(rest)

    @staticmethod
    def _parse_head(head: bytes) -> tuple[str | None, str, list[tuple[str, str]]]:
        lines = head.split(b"\r\n")
        try:
            request_line = lines[0].decode("latin-1")
            method, target, _version = request_line.split(" ", 2)
        except (UnicodeDecodeError, ValueError):
            return None, "", []
        if not method or not method.isascii() or not target:
            return None, "", []
        headers: list[tuple[str, str]] = []
        for raw_line in lines[1:]:
            if not raw_line:
                continue
            name, separator, value = raw_line.partition(b":")
            if not separator:
                continue
            headers.append((name.decode("latin-1").strip(), value.decode("latin-1").strip()))
        return method, target, headers

    @staticmethod
    def _parse_authority(target: str) -> tuple[str | None, int]:
        target = target.strip()
        if target.startswith("["):
            end = target.find("]")
            if end < 0:
                return None, 0
            host = target[1:end]
            rest = target[end + 1 :]
            if not rest.startswith(":"):
                return None, 0
            port_text = rest[1:]
        else:
            host, separator, port_text = target.rpartition(":")
            if not separator or not host:
                return None, 0
        if not port_text.isdigit():
            return None, 0
        port = int(port_text)
        if not 1 <= port <= 65535:
            return None, 0
        return host, port

    @staticmethod
    def _build_request(
        method: str, host: str, path: str, headers: list[tuple[str, str]]
    ) -> bytes:
        lines = [f"{method} {path} HTTP/1.1".encode("latin-1")]
        has_host = False
        for name, value in headers:
            lowered = name.lower()
            if lowered in {
                "proxy-connection",
                "proxy-authorization",
                "connection",
                "keep-alive",
            }:
                continue
            if lowered == "host":
                has_host = True
            lines.append(f"{name}: {value}".encode("latin-1"))
        if not has_host:
            lines.append(f"Host: {host}".encode("latin-1"))
        lines.append(b"Connection: close")
        return b"\r\n".join(lines) + b"\r\n\r\n"

    # -- IO helpers ----------------------------------------------------------

    @staticmethod
    async def _write(writer: asyncio.StreamWriter, data: bytes) -> None:
        writer.write(data)
        await writer.drain()

    @staticmethod
    async def _close_writer(writer: asyncio.StreamWriter | None) -> None:
        if writer is None:
            return
        try:
            writer.close()
            await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
        except Exception:
            pass

    @staticmethod
    def _error_bytes(status: int, text: str) -> bytes:
        body = text.encode("utf-8", "replace")
        head = (
            f"HTTP/1.1 {status} Error\r\n"
            "Content-Type: text/plain; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        return head + body

    async def _send_error_async(
        self, writer: asyncio.StreamWriter, status: int, text: str
    ) -> None:
        self._count_error()
        with contextlib.suppress(OSError, ConnectionError, RuntimeError):
            await self._write(writer, self._error_bytes(status, text))

    async def _safe_error_async(
        self, writer: asyncio.StreamWriter, status: int, text: str
    ) -> None:
        with contextlib.suppress(OSError, ConnectionError, RuntimeError):
            await self._send_error_async(writer, status, text)
