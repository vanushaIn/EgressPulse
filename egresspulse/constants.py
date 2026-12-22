"""Shared constants for the EgressPulse agent and control plane."""

from __future__ import annotations

APP_NAME = "EgressPulse"
AGENT_NAME = "egresspulse-agent"
API_NAME = "egresspulse-api"
VERSION = "1.0.0"

# Network defaults. The agent binds its transport endpoint on loopback only;
# the metrics listener is exposed for Prometheus.
DEFAULT_BIND_HOST = "127.0.0.1"
DEFAULT_BIND_PORT = 1819
DEFAULT_METRICS_HOST = "0.0.0.0"
DEFAULT_METRICS_PORT = 9100
DEFAULT_API_HOST = "0.0.0.0"
DEFAULT_API_PORT = 8080

# Synthetic probe defaults. Targets are HTTPS endpoints that return a small
# machine-readable body and a speed-test endpoint with /__down and /__up.
DEFAULT_TARGET = "https://www.cloudflare.com/cdn-cgi/trace"
DEFAULT_SPEED_TARGET = "https://speed.cloudflare.com"
TRACE_HOST = "www.cloudflare.com"
TRACE_PATH = "/cdn-cgi/trace"

DEFAULT_INTERVAL = 60.0
DEFAULT_TIMEOUT = 20.0
DEFAULT_DOWNLOAD_BYTES = 2 * 1024 * 1024
DEFAULT_UPLOAD_BYTES = 1 * 1024 * 1024
DEFAULT_FALLBACK_TIMEOUT = 12.0
DEFAULT_HEALTH_TIMEOUT = 5.0
DEFAULT_STARTUP_TIMEOUT = 30.0
DEFAULT_TRANSPORT_TIMEOUT = 90.0

# Inner packet size used by the chained NAT64 profile. 1280 avoids
# fragmentation after the second encapsulation layer.
INNER_MTU_MIN = 1200
INNER_MTU_MAX = 1380
INNER_MTU_DEFAULT = 1280

NAT64_CHOICES = ("GB", "NL", "FI", "US")
NAT64_DEFAULT = "GB"

TRANSPORT_MODES = ("auto", "h3", "h2")
SCAN_MODES = ("turbo", "balanced", "thorough", "verified", "ironclad")
SCAN_FLAGS = {
    "turbo": "--turbo",
    "balanced": "--balanced",
    "thorough": "--thorough",
    "verified": "--verified",
    "ironclad": "--ironclad",
}
IP_FLAGS = {"v4": "-4", "v6": "-6", "both": "--dual"}

# Windows process exit code for a process stopped by Ctrl+C / Ctrl+Break.
STATUS_CONTROL_C_EXIT = 0xC000013A

# Flags owned by the agent. Passing them through extra_args would make the
# generated command line contradictory, so they are rejected and reported.
MANAGED_FLAGS = frozenset(
    {
        "--bind",
        "--protocol",
        "--masque",
        "--wg",
        "--wireguard",
        "--gool",
        "--wiw",
        "--mim",
        "--masque-in-masque",
        "--h2",
        "--http2",
        "--h3",
        "--quic",
        "--fragment",
        "--fragment-size",
        "--fragment-delay",
        "-4",
        "-6",
        "--dual",
        "--ip",
        "--scan",
        "--turbo",
        "--balanced",
        "--thorough",
        "--verified",
        "--stealth",
        "--ironclad",
        "--inner-mtu",
        "--nat64",
    }
)

# Lab-only HTTP-to-SOCKS5 bridge. Disabled by default; it exists to compare a
# browser-style HTTP path with the native SOCKS5 path in controlled tests.
BRIDGE_IDLE_TIMEOUT_DEFAULT = 120.0
BRIDGE_CHUNK_SIZE = 64 * 1024
BRIDGE_MIN_SOCK_BUF = 256 * 1024
BRIDGE_DEFAULT_SOCK_BUF = 512 * 1024
BRIDGE_MAX_SOCK_BUF = 1024 * 1024

# Prometheus metric names (stable public contract).
METRIC_RTT = "egresspulse_probe_rtt_ms"
METRIC_TLS = "egresspulse_tls_handshake_ms"
METRIC_DOWNLOAD = "egresspulse_download_mbps"
METRIC_UPLOAD = "egresspulse_upload_mbps"
METRIC_SUCCESS = "egresspulse_probe_success"
METRIC_FALLBACK = "egresspulse_h2_h3_fallback_total"
METRIC_DURATION = "egresspulse_probe_duration_seconds"
METRIC_PROBES = "egresspulse_probes_total"
METRIC_GEO = "egresspulse_geo_match"
METRIC_BUILD = "egresspulse_build_info"
