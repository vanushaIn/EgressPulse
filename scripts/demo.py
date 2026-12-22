#!/usr/bin/env python3
"""Offline end-to-end demo used by ``make demo``.

Starts a loopback HTTP origin, runs one probe cycle for all three presets in
direct baseline mode, scrapes the agent's ``/metrics`` endpoint and prints the
results. No external network access or transport engine binary is required.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# Allow running as ``python scripts/demo.py`` without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from egresspulse.config import AgentConfig  # noqa: E402
from egresspulse.logging_setup import setup_logging  # noqa: E402
from egresspulse.metrics import EgressMetrics, MetricsServer  # noqa: E402
from egresspulse.probe import ProbeResult  # noqa: E402
from egresspulse.runner import ProbeRunner  # noqa: E402

TRACE_BODY = b"fl=1\nip=203.0.113.7\nloc=GB\ncolo=LHR\n"
REQUIRED_METRICS = (
    "egresspulse_probe_rtt_ms",
    "egresspulse_tls_handshake_ms",
    "egresspulse_upload_mbps",
    "egresspulse_download_mbps",
    "egresspulse_probe_success",
    "egresspulse_h2_h3_fallback_total",
)
PROFILES = ("http2-probe", "http3-probe", "nat64-transition")


class _OriginHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _respond(self, body: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path in ("/cdn-cgi/trace", "/trace"):
            self._respond(TRACE_BODY)
        elif path == "/__down":
            size = 64 * 1024
            query = self.path.partition("?")[2]
            for pair in query.split("&"):
                key, _, value = pair.partition("=")
                if key == "bytes" and value.isdigit():
                    size = max(0, min(int(value), 8 * 1024 * 1024))
            self._respond(b"x" * size)
        else:
            self._respond(b"ok\n")

    def do_POST(self) -> None:  # noqa: N802
        remaining = int(self.headers.get("Content-Length", "0") or 0)
        while remaining > 0:
            chunk = self.rfile.read(min(65536, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
        self._respond(b"ok\n")


def _serve_origin() -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _OriginHandler)
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.05},
        name="egresspulse-demo-origin",
        daemon=True,
    )
    thread.start()
    return server


def _format_row(result: ProbeResult) -> str:
    def fmt(value: float | None, digits: int = 1) -> str:
        return "-" if value is None else f"{value:.{digits}f}"

    return (
        f"{result.profile:<20} "
        f"{result.transport:<8} "
        f"{'yes' if result.success else 'no':<7} "
        f"{fmt(result.rtt_ms):>8} "
        f"{fmt(result.tls_ms):>8} "
        f"{fmt(result.download_mbps, 2):>9} "
        f"{fmt(result.upload_mbps, 2):>8}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run an offline EgressPulse demo cycle.")
    parser.add_argument("--download-bytes", type=int, default=256 * 1024)
    parser.add_argument("--upload-bytes", type=int, default=128 * 1024)
    parser.add_argument("--json", action="store_true", help="Print the full /metrics payload only.")
    args = parser.parse_args(argv)

    origin = _serve_origin()
    base_url = f"http://127.0.0.1:{origin.server_address[1]}"
    try:
        with tempfile.TemporaryDirectory(prefix="egresspulse-demo-") as tmp:
            config = AgentConfig(
                profiles=PROFILES,
                targets=(f"{base_url}/cdn-cgi/trace",),
                speed_target=base_url,
                metrics_host="127.0.0.1",
                metrics_port=0,
                interval=5,
                timeout=10,
                download_bytes=args.download_bytes,
                upload_bytes=args.upload_bytes,
                direct=True,
                data_dir=tmp,
            )
            log = setup_logging(None, False)
            metrics = EgressMetrics()
            metrics_server = MetricsServer(metrics.registry, config.metrics_host, 0, log)
            runner = ProbeRunner(config, log, metrics)
            try:
                port = metrics_server.start()
                results = runner.run_cycle()
                url = f"http://127.0.0.1:{port}/metrics"
                with urllib.request.urlopen(url, timeout=5) as response:  # noqa: S310
                    exposition = response.read().decode("utf-8")
            finally:
                runner.close()
                metrics_server.stop()
    finally:
        origin.shutdown()
        origin.server_close()

    missing = [name for name in REQUIRED_METRICS if name not in exposition]
    if args.json:
        sys.stdout.write(exposition)
        return 0 if not missing else 1

    print(f"EgressPulse demo: offline direct baseline against {base_url}")
    print(f"{'profile':<20} {'transport':<8} {'success':<7} {'rtt_ms':>8} {'tls_ms':>8} "
          f"{'down_mbps':>9} {'up_mbps':>8}")
    for result in results:
        print(_format_row(result))
    print(f"\n--- GET {url} ---")
    sys.stdout.write(exposition)
    if missing:
        print(f"demo: missing required metrics: {', '.join(missing)}", file=sys.stderr)
        return 1
    print("demo: /metrics exposes all required EgressPulse metric families")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
