"""Prometheus text exposition, a tiny registry and the agent HTTP server.

The implementation is dependency-free so the agent image stays small and the
metric contract is easy to unit-test.
"""

from __future__ import annotations

import logging
import socket
import threading
from collections.abc import Iterable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from .constants import (
    METRIC_BUILD,
    METRIC_DOWNLOAD,
    METRIC_DURATION,
    METRIC_FALLBACK,
    METRIC_GEO,
    METRIC_PROBES,
    METRIC_RTT,
    METRIC_SUCCESS,
    METRIC_TLS,
    METRIC_UPLOAD,
    VERSION,
)

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


def _escape(value: str) -> str:
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace('"', '\\"')
    )


def _format_value(value: float) -> str:
    number = float(value)
    if number != number:
        return "NaN"
    if number == float("inf"):
        return "+Inf"
    if number == float("-inf"):
        return "-Inf"
    if number == int(number) and abs(number) < 1e15:
        return str(int(number))
    return repr(number)


class Metric:
    """One Prometheus family (gauge or counter) with label support."""

    def __init__(
        self,
        name: str,
        help_text: str,
        kind: str,
        label_names: Iterable[str] = (),
    ) -> None:
        if kind not in ("gauge", "counter"):
            raise ValueError("kind must be gauge or counter")
        self.name = name
        self.help = help_text
        self.kind = kind
        self.label_names = tuple(label_names)
        if len(set(self.label_names)) != len(self.label_names):
            raise ValueError("duplicate label names")
        self._values: dict[tuple[str, ...], float] = {}
        self._lock = threading.Lock()

    def _key(self, labels: dict[str, Any]) -> tuple[str, ...]:
        if set(labels) != set(self.label_names):
            raise ValueError(
                f"{self.name}: expected labels {self.label_names}, got {sorted(labels)}"
            )
        return tuple(str(labels[name]) for name in self.label_names)

    def set(self, value: float, **labels: Any) -> None:
        key = self._key(labels)
        with self._lock:
            self._values[key] = float(value)

    def inc(self, amount: float = 1.0, **labels: Any) -> None:
        key = self._key(labels)
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + float(amount)

    def get(self, **labels: Any) -> float | None:
        key = self._key(labels)
        with self._lock:
            return self._values.get(key)

    def remove(self, **labels: Any) -> None:
        key = self._key(labels)
        with self._lock:
            self._values.pop(key, None)

    def render(self) -> list[str]:
        lines = [f"# HELP {self.name} {_escape(self.help)}", f"# TYPE {self.name} {self.kind}"]
        with self._lock:
            items = sorted(self._values.items())
        for key, value in items:
            if self.label_names:
                pairs = ",".join(
                    f'{name}="{_escape(raw)}"'
                    for name, raw in zip(self.label_names, key, strict=True)
                )
                lines.append(f"{self.name}{{{pairs}}} {_format_value(value)}")
            else:
                lines.append(f"{self.name} {_format_value(value)}")
        return lines


class Registry:
    """A collection of metric families rendered in Prometheus text format."""

    def __init__(self) -> None:
        self._metrics: dict[str, Metric] = {}
        self._lock = threading.Lock()

    def register(
        self, name: str, help_text: str, kind: str, labels: Iterable[str] = ()
    ) -> Metric:
        with self._lock:
            if name in self._metrics:
                raise ValueError(f"metric {name} already registered")
            metric = Metric(name, help_text, kind, labels)
            self._metrics[name] = metric
            return metric

    def gauge(self, name: str, help_text: str, labels: Iterable[str] = ()) -> Metric:
        return self.register(name, help_text, "gauge", labels)

    def counter(self, name: str, help_text: str, labels: Iterable[str] = ()) -> Metric:
        return self.register(name, help_text, "counter", labels)

    def metric(self, name: str) -> Metric:
        return self._metrics[name]

    def render(self) -> str:
        chunks: list[str] = []
        with self._lock:
            metrics = list(self._metrics.values())
        for metric in metrics:
            chunks.extend(metric.render())
        return "\n".join(chunks) + ("\n" if chunks else "")


def _url_host(url: str) -> str:
    try:
        parsed = urlsplit(url)
        return parsed.hostname or url
    except ValueError:
        return url


class EgressMetrics:
    """The EgressPulse metric contract built on top of :class:`Registry`."""

    def __init__(self, registry: Registry | None = None) -> None:
        self.registry = registry or Registry()
        labels = ("profile", "target", "transport")
        self.rtt = self.registry.gauge(
            METRIC_RTT, "Round-trip time (time to first byte) in milliseconds.", labels
        )
        self.tls = self.registry.gauge(
            METRIC_TLS, "TLS handshake duration in milliseconds.", labels
        )
        self.download = self.registry.gauge(
            METRIC_DOWNLOAD, "Measured download throughput in Mbit/s.", labels
        )
        self.upload = self.registry.gauge(
            METRIC_UPLOAD, "Measured upload throughput in Mbit/s.", labels
        )
        self.success = self.registry.gauge(
            METRIC_SUCCESS, "1 when the last probe succeeded, 0 otherwise.", labels
        )
        self.duration = self.registry.gauge(
            METRIC_DURATION,
            "Duration of the last probe cycle in seconds.",
            labels,
        )
        self.fallback = self.registry.counter(
            METRIC_FALLBACK,
            "Number of automatic HTTP/3 to HTTP/2 transport fallbacks.",
            labels,
        )
        self.probes = self.registry.counter(
            METRIC_PROBES,
            "Total probe executions by result.",
            ("profile", "result"),
        )
        self.geo = self.registry.gauge(
            METRIC_GEO,
            "1 when the observed egress region matches the expected region, 0 otherwise.",
            ("profile", "expected_region", "observed_region"),
        )
        self.build = self.registry.gauge(
            METRIC_BUILD, "Build information.", ("version",)
        )
        self.build.set(1, version=VERSION)

    def record_fallback(self, profile: str, target: str, transport: str = "h3") -> None:
        """Count one automatic fallback from ``transport`` to the next attempt."""
        self.fallback.inc(
            1, profile=profile, target=_url_host(target), transport=transport
        )

    def record_probe(self, result: Any) -> None:
        profile = result.profile
        transport = result.transport
        for target in getattr(result, "targets", ()):
            target_host = _url_host(target.target)
            labels = {"profile": profile, "target": target_host, "transport": transport}
            self.success.set(1 if target.success else 0, **labels)
            self.rtt.set(float(target.rtt_ms or 0.0), **labels)
            self.tls.set(float(target.tls_ms or 0.0), **labels)
            self.duration.set(float(result.duration_ms) / 1000.0, **labels)

        speed_host = _url_host(result.speed_target or result.target)
        speed_labels = {
            "profile": profile,
            "target": speed_host,
            "transport": transport,
        }
        if result.speed_target:
            self.download.set(float(result.download_mbps or 0.0), **speed_labels)
            self.upload.set(float(result.upload_mbps or 0.0), **speed_labels)
            self.duration.set(float(result.duration_ms) / 1000.0, **speed_labels)

        self.probes.inc(1, profile=profile, result="success" if result.success else "failure")

        if result.expected_region:
            observed = result.observed_region or "unknown"
            self.geo.set(
                1 if result.geo_match else 0,
                profile=profile,
                expected_region=result.expected_region,
                observed_region=observed,
            )


class _MetricsHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], registry: Registry) -> None:
        self.registry = registry
        super().__init__(address, _MetricsHandler)


class _MetricsHTTPServerV6(_MetricsHTTPServer):
    address_family = socket.AF_INET6


class _MetricsHandler(BaseHTTPRequestHandler):
    server_version = "EgressPulseMetrics/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        registry: Registry = self.server.registry  # type: ignore[attr-defined]
        if path == "/metrics":
            body = registry.render().encode("utf-8")
            self._send(200, body, CONTENT_TYPE)
        elif path in ("/healthz", "/readyz"):
            self._send(200, b"ok\n", "text/plain; charset=utf-8")
        else:
            self._send(404, b"not found\n", "text/plain; charset=utf-8")

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()


class MetricsServer:
    """Serves ``/metrics``, ``/healthz`` and ``/readyz`` on a daemon thread."""

    def __init__(
        self,
        registry: Registry,
        host: str = "0.0.0.0",
        port: int = 9100,
        logger: logging.Logger | None = None,
    ) -> None:
        self.registry = registry
        self.host = host
        self.port = int(port)
        self.log = logger or logging.getLogger("egresspulse")
        self._httpd: _MetricsHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    @property
    def address(self) -> str:
        host, port = self.host, self.port
        if ":" in host:
            return f"[{host}]:{port}"
        return f"{host}:{port}"

    def start(self) -> int:
        with self._lock:
            if self._httpd is not None:
                return self.port
            cls = _MetricsHTTPServerV6 if ":" in self.host else _MetricsHTTPServer
            httpd = cls((self.host, self.port), self.registry)
            self.port = int(httpd.server_address[1])
            self._httpd = httpd
            self._thread = threading.Thread(
                target=httpd.serve_forever,
                kwargs={"poll_interval": 0.2},
                name="egresspulse-metrics",
                daemon=True,
            )
            self._thread.start()
        self.log.info("Metrics listening on %s", self.address)
        return self.port

    def stop(self) -> None:
        with self._lock:
            httpd, thread = self._httpd, self._thread
            self._httpd = None
            self._thread = None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)
