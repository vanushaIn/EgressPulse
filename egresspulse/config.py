"""Agent, runner and API configuration with environment overrides."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .constants import (
    DEFAULT_API_HOST,
    DEFAULT_API_PORT,
    DEFAULT_BIND_HOST,
    DEFAULT_BIND_PORT,
    DEFAULT_DOWNLOAD_BYTES,
    DEFAULT_FALLBACK_TIMEOUT,
    DEFAULT_HEALTH_TIMEOUT,
    DEFAULT_INTERVAL,
    DEFAULT_METRICS_HOST,
    DEFAULT_METRICS_PORT,
    DEFAULT_STARTUP_TIMEOUT,
    DEFAULT_TIMEOUT,
    DEFAULT_TRANSPORT_TIMEOUT,
    DEFAULT_UPLOAD_BYTES,
    INNER_MTU_DEFAULT,
    INNER_MTU_MAX,
    INNER_MTU_MIN,
    NAT64_CHOICES,
    NAT64_DEFAULT,
    SCAN_MODES,
    TRANSPORT_MODES,
)
from .profiles import DEFAULT_PROFILE_NAMES


class ConfigError(ValueError):
    """Invalid configuration value."""


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off", ""):
        return False
    return default


def _as_int(value: Any, default: int) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


def _csv(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, (list, tuple)):
        return tuple(str(item).strip() for item in value if str(item).strip())
    return tuple(part.strip() for part in str(value).split(",") if part.strip())


def default_data_dir() -> Path:
    override = os.environ.get("EGRESSPULSE_DATA_DIR", "").strip()
    if override:
        return Path(override)
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home())
        return Path(base) / "EgressPulse"
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "egresspulse"


def parse_host_port(value: str, *, default_host: str, default_port: int) -> tuple[str, int]:
    """Parse ``host:port`` or ``[v6]:port``; bare port means default host."""
    text = (value or "").strip()
    if not text:
        return default_host, default_port
    if text.isdigit():
        port = int(text)
        if not 1 <= port <= 65535:
            raise ConfigError(f"port out of range: {port}")
        return default_host, port
    if text.startswith("["):
        host, sep, rest = text[1:].partition("]")
        if not sep or not rest.startswith(":"):
            raise ConfigError(f"invalid host:port: {value!r}")
        port_text = rest[1:]
    else:
        host, sep, port_text = text.rpartition(":")
        if not sep or host.count(":") > 1:
            raise ConfigError(f"invalid host:port: {value!r} (bracket IPv6 addresses)")
    if not host or not port_text.isdigit():
        raise ConfigError(f"invalid host:port: {value!r}")
    port = int(port_text)
    if not 1 <= port <= 65535:
        raise ConfigError(f"port out of range: {port}")
    return host, port


@dataclass
class AgentConfig:
    """Settings of the ``egresspulse agent`` process."""

    profiles: tuple[str, ...] = DEFAULT_PROFILE_NAMES
    targets: tuple[str, ...] = ()
    speed_target: str | None = None
    metrics_host: str = DEFAULT_METRICS_HOST
    metrics_port: int = DEFAULT_METRICS_PORT
    interval: float = DEFAULT_INTERVAL
    timeout: float = DEFAULT_TIMEOUT
    download_bytes: int = DEFAULT_DOWNLOAD_BYTES
    upload_bytes: int = DEFAULT_UPLOAD_BYTES
    aether_path: str = ""
    bind_host: str = DEFAULT_BIND_HOST
    bind_port: int = DEFAULT_BIND_PORT
    scan_mode: str = "balanced"
    ip_version: str = "v4"
    inner_mtu: int = INNER_MTU_DEFAULT
    nat64: str = NAT64_DEFAULT
    transport: str = "auto"
    fallback_timeout: float = DEFAULT_FALLBACK_TIMEOUT
    startup_timeout: float = DEFAULT_STARTUP_TIMEOUT
    transport_timeout: float = DEFAULT_TRANSPORT_TIMEOUT
    health_timeout: float = DEFAULT_HEALTH_TIMEOUT
    lab_bridge: bool = False
    lab_bridge_port: int = 0
    expose_socks: str = ""
    direct: bool = False
    once: bool = False
    debug: bool = False
    data_dir: str = ""
    api_url: str = ""
    profiles_file: str = ""
    expected_region: str | None = None

    def __post_init__(self) -> None:
        self.profiles = tuple(self.profiles) or DEFAULT_PROFILE_NAMES
        self.targets = tuple(self.targets)
        if not INNER_MTU_MIN <= int(self.inner_mtu) <= INNER_MTU_MAX:
            raise ConfigError(
                f"inner_mtu must be {INNER_MTU_MIN}..{INNER_MTU_MAX}"
            )
        self.nat64 = str(self.nat64).strip().upper()
        if self.nat64 not in NAT64_CHOICES:
            raise ConfigError(f"nat64 must be one of {', '.join(NAT64_CHOICES)}")
        self.transport = str(self.transport).strip().lower()
        if self.transport not in TRANSPORT_MODES:
            raise ConfigError(f"transport must be one of {', '.join(TRANSPORT_MODES)}")
        if self.scan_mode not in SCAN_MODES:
            raise ConfigError(f"scan_mode must be one of {', '.join(SCAN_MODES)}")
        if self.ip_version not in ("v4", "v6", "both"):
            raise ConfigError("ip_version must be v4, v6 or both")
        if not 0 <= int(self.metrics_port) <= 65535:
            raise ConfigError("metrics_port must be 0..65535 (0 selects an ephemeral port)")
        if not 1 <= int(self.bind_port) <= 65535:
            raise ConfigError("bind_port must be 1..65535")
        if not 0 <= int(self.lab_bridge_port) <= 65535:
            raise ConfigError("lab_bridge_port must be 0..65535")
        if int(self.download_bytes) < 0 or int(self.upload_bytes) < 0:
            raise ConfigError("download_bytes/upload_bytes must be >= 0")
        if float(self.interval) < 5.0:
            raise ConfigError("interval must be >= 5 seconds")
        if float(self.timeout) < 1.0:
            raise ConfigError("timeout must be >= 1 second")
        if float(self.fallback_timeout) < 1.0:
            raise ConfigError("fallback_timeout must be >= 1 second")
        if self.expose_socks:
            host, port = parse_host_port(
                self.expose_socks,
                default_host=self.bind_host,
                default_port=self.bind_port,
            )
            self.bind_host, self.bind_port = host, port
        if self.speed_target is not None:
            # None means "keep the profile default"; an empty string means
            # "throughput probes disabled" (CLI/env value "none").
            speed_text = str(self.speed_target).strip()
            self.speed_target = "" if speed_text.lower() in ("", "none", "null") else speed_text
        if self.expected_region is not None:
            self.expected_region = str(self.expected_region).strip().upper() or None

    @property
    def data_path(self) -> Path:
        return Path(self.data_dir) if self.data_dir else default_data_dir()

    @property
    def log_path(self) -> Path:
        return self.data_path / "egresspulse.log"

    @property
    def work_dir(self) -> Path:
        return self.data_path / "work"

    def port_for(self, index: int) -> int:
        return int(self.bind_port) + int(index)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AgentConfig:
        profiles = data.get("profiles", DEFAULT_PROFILE_NAMES)
        targets = data.get("targets", ())
        return cls(
            profiles=tuple(profiles) if isinstance(profiles, (list, tuple)) else _csv(profiles),
            targets=tuple(targets) if isinstance(targets, (list, tuple)) else _csv(targets),
            speed_target=data.get("speed_target"),
            metrics_host=str(data.get("metrics_host", DEFAULT_METRICS_HOST)),
            metrics_port=_as_int(data.get("metrics_port"), DEFAULT_METRICS_PORT),
            interval=_as_float(data.get("interval"), DEFAULT_INTERVAL),
            timeout=_as_float(data.get("timeout"), DEFAULT_TIMEOUT),
            download_bytes=_as_int(data.get("download_bytes"), DEFAULT_DOWNLOAD_BYTES),
            upload_bytes=_as_int(data.get("upload_bytes"), DEFAULT_UPLOAD_BYTES),
            aether_path=str(data.get("aether_path", "")),
            bind_host=str(data.get("bind_host", DEFAULT_BIND_HOST)),
            bind_port=_as_int(data.get("bind_port"), DEFAULT_BIND_PORT),
            scan_mode=str(data.get("scan_mode", "balanced")),
            ip_version=str(data.get("ip_version", "v4")),
            inner_mtu=_as_int(data.get("inner_mtu"), INNER_MTU_DEFAULT),
            nat64=str(data.get("nat64", NAT64_DEFAULT)),
            transport=str(data.get("transport", "auto")),
            fallback_timeout=_as_float(
                data.get("fallback_timeout"), DEFAULT_FALLBACK_TIMEOUT
            ),
            startup_timeout=_as_float(
                data.get("startup_timeout"), DEFAULT_STARTUP_TIMEOUT
            ),
            transport_timeout=_as_float(
                data.get("transport_timeout"), DEFAULT_TRANSPORT_TIMEOUT
            ),
            health_timeout=_as_float(
                data.get("health_timeout"), DEFAULT_HEALTH_TIMEOUT
            ),
            lab_bridge=_as_bool(data.get("lab_bridge"), False),
            lab_bridge_port=_as_int(data.get("lab_bridge_port"), 0),
            expose_socks=str(data.get("expose_socks", "")),
            direct=_as_bool(data.get("direct"), False),
            once=_as_bool(data.get("once"), False),
            debug=_as_bool(data.get("debug"), False),
            data_dir=str(data.get("data_dir", "")),
            api_url=str(data.get("api_url", "")),
            profiles_file=str(data.get("profiles_file", "")),
            expected_region=data.get("expected_region"),
        )

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> AgentConfig:
        source = os.environ if env is None else env

        def get(name: str, default: Any = None) -> Any:
            return source.get(f"EGRESSPULSE_{name}", default)

        data: dict[str, Any] = {
            "profiles": _csv(get("PROFILES")) or DEFAULT_PROFILE_NAMES,
            "targets": _csv(get("TARGETS")),
            "speed_target": get("SPEED_TARGET"),
            "metrics_host": get("METRICS_HOST", DEFAULT_METRICS_HOST),
            "metrics_port": get("METRICS_PORT", DEFAULT_METRICS_PORT),
            "interval": get("INTERVAL", DEFAULT_INTERVAL),
            "timeout": get("TIMEOUT", DEFAULT_TIMEOUT),
            "download_bytes": get("DOWNLOAD_BYTES", DEFAULT_DOWNLOAD_BYTES),
            "upload_bytes": get("UPLOAD_BYTES", DEFAULT_UPLOAD_BYTES),
            "aether_path": get("AETHER", ""),
            "bind_host": get("BIND_HOST", DEFAULT_BIND_HOST),
            "bind_port": get("BIND_PORT", DEFAULT_BIND_PORT),
            "scan_mode": get("SCAN_MODE", "balanced"),
            "ip_version": get("IP_VERSION", "v4"),
            "inner_mtu": get("INNER_MTU", INNER_MTU_DEFAULT),
            "nat64": get("NAT64", NAT64_DEFAULT),
            "transport": get("TRANSPORT", "auto"),
            "fallback_timeout": get("FALLBACK_TIMEOUT", DEFAULT_FALLBACK_TIMEOUT),
            "startup_timeout": get("STARTUP_TIMEOUT", DEFAULT_STARTUP_TIMEOUT),
            "transport_timeout": get("TRANSPORT_TIMEOUT", DEFAULT_TRANSPORT_TIMEOUT),
            "health_timeout": get("HEALTH_TIMEOUT", DEFAULT_HEALTH_TIMEOUT),
            "lab_bridge": get("LAB_BRIDGE", False),
            "lab_bridge_port": get("LAB_BRIDGE_PORT", 0),
            "expose_socks": get("EXPOSE_SOCKS", ""),
            "direct": get("DIRECT", False),
            "debug": get("DEBUG", False),
            "data_dir": get("DATA_DIR", ""),
            "api_url": get("API_URL", ""),
            "profiles_file": get("PROFILES_FILE", ""),
            "expected_region": get("EXPECTED_REGION"),
        }
        return cls.from_dict(data)

    def to_dict(self) -> dict[str, Any]:
        return {
            "profiles": list(self.profiles),
            "targets": list(self.targets),
            "speed_target": self.speed_target,
            "metrics_host": self.metrics_host,
            "metrics_port": self.metrics_port,
            "interval": self.interval,
            "timeout": self.timeout,
            "download_bytes": self.download_bytes,
            "upload_bytes": self.upload_bytes,
            "aether_path": self.aether_path,
            "bind_host": self.bind_host,
            "bind_port": self.bind_port,
            "scan_mode": self.scan_mode,
            "ip_version": self.ip_version,
            "inner_mtu": self.inner_mtu,
            "nat64": self.nat64,
            "transport": self.transport,
            "fallback_timeout": self.fallback_timeout,
            "startup_timeout": self.startup_timeout,
            "transport_timeout": self.transport_timeout,
            "health_timeout": self.health_timeout,
            "lab_bridge": self.lab_bridge,
            "lab_bridge_port": self.lab_bridge_port,
            "expose_socks": self.expose_socks,
            "direct": self.direct,
            "once": self.once,
            "debug": self.debug,
            "data_dir": self.data_dir,
            "api_url": self.api_url,
            "profiles_file": self.profiles_file,
            "expected_region": self.expected_region,
        }


@dataclass
class ApiConfig:
    host: str = DEFAULT_API_HOST
    port: int = DEFAULT_API_PORT
    profiles_path: str = ""
    seed_path: str = ""
    log_level: str = "info"

    def __post_init__(self) -> None:
        if not 1 <= int(self.port) <= 65535:
            raise ConfigError("port must be 1..65535")

    @property
    def store_path(self) -> Path:
        if self.profiles_path:
            return Path(self.profiles_path)
        return default_data_dir() / "profiles.json"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> ApiConfig:
        source = os.environ if env is None else env
        return cls(
            host=source.get("EGRESSPULSE_API_HOST", DEFAULT_API_HOST),
            port=_as_int(source.get("EGRESSPULSE_API_PORT"), DEFAULT_API_PORT),
            profiles_path=source.get("EGRESSPULSE_PROFILES_PATH", ""),
            seed_path=source.get("EGRESSPULSE_PROFILES_SEED", ""),
            log_level=source.get("EGRESSPULSE_LOG_LEVEL", "info"),
        )


def load_agent_config_file(path: Path) -> dict[str, Any]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ConfigError("agent config file must contain a JSON object")
    return data
