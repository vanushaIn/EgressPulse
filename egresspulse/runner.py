"""Probe runner: orchestrates transports, probes, fallback, metrics and reporting.

The runner owns one upstream transport session per profile. A session is
started lazily on the first probe cycle and reused while it is alive. When an
HTTP/3 transport cannot be started, or a probe fails through it and the profile
declares an HTTP/2 fallback, the runner switches to HTTP/2, counts the fallback
in ``egresspulse_h2_h3_fallback_total`` and keeps the profile on the fallback
transport until the session is recreated.

When no transport engine binary is available (or ``--direct`` is set) the
runner executes direct baseline probes. This is the documented lab/CI mode.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from .config import AgentConfig, ConfigError
from .lab_bridge import LabBridge
from .metrics import EgressMetrics
from .probe import ProbeResult, TargetProbe, format_result_line, run_probe
from .profiles import (
    DEFAULT_PROFILE_NAMES,
    ProbeProfile,
    ProfileError,
    load_profiles,
    resolve_profiles,
)
from .transport import (
    StartError,
    TransportSession,
    build_launch_plan,
    log_launch_plan,
    transport_sequence,
)


class SessionLike(Protocol):
    """The subset of :class:`TransportSession` used by the runner."""

    def start(self) -> None: ...

    def stop(self, grace: float = 6.0) -> None: ...

    def wait_status(
        self,
        progress: Callable[[str], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
        early_timeout: float | None = None,
        abort_check: Callable[[Any], str | None] | None = None,
    ) -> tuple[str, str | None]: ...

    def is_alive(self) -> bool: ...


SessionFactory = Callable[[ProbeProfile, str, str, int], SessionLike]
ProbeFn = Callable[..., ProbeResult]


@dataclass
class _ProfileState:
    profile: ProbeProfile
    index: int
    transport_index: int = 0
    session: SessionLike | None = None
    active_transport: str | None = None
    bridge: LabBridge | None = None


def resolve_aether_binary(config: AgentConfig) -> Path | None:
    """Locate the upstream transport engine binary, or return None.

    ``--aether`` / ``EGRESSPULSE_AETHER`` is a strict setting: a missing path is
    a configuration error. ``AETHER_BINARY`` is the container image hint: it is
    used when the file exists and otherwise ignored so the agent falls back to
    direct baseline probes (lab/CI mode).
    """
    if config.aether_path:
        candidate = Path(config.aether_path).expanduser()
        if candidate.is_file():
            return candidate
        found = shutil.which(config.aether_path)
        if found:
            return Path(found)
        raise ConfigError(f"transport engine binary not found: {config.aether_path}")
    container_hint = os.environ.get("AETHER_BINARY", "").strip()
    if container_hint:
        candidate = Path(container_hint).expanduser()
        if candidate.is_file():
            return candidate
    for name in ("aether", "aether.exe"):
        found = shutil.which(name)
        if found:
            return Path(found)
    return None


class ProbeRunner:
    """Runs the selected probe profiles and publishes their results."""

    def __init__(
        self,
        config: AgentConfig,
        logger: logging.Logger | None = None,
        metrics: EgressMetrics | None = None,
        *,
        session_factory: SessionFactory | None = None,
        probe_fn: ProbeFn | None = None,
        direct: bool | None = None,
        aether_binary: Path | str | None = None,
    ) -> None:
        self.config = config
        self.log = logger or logging.getLogger("egresspulse")
        self.metrics = metrics or EgressMetrics()
        self.probe_fn: ProbeFn = probe_fn or run_probe
        self._session_factory_override = session_factory

        self.profiles = self._resolve_profiles()
        self.states: dict[str, _ProfileState] = {
            profile.name: _ProfileState(profile=profile, index=index)
            for index, profile in enumerate(self.profiles)
        }

        if direct is not None:
            self.direct = bool(direct)
            self.aether_binary: Path | None = None
        elif config.direct:
            self.direct = True
            self.aether_binary = None
        else:
            binary = (
                Path(aether_binary).expanduser()
                if aether_binary is not None
                else resolve_aether_binary(config)
            )
            if binary is not None and not binary.is_file():
                raise ConfigError(f"transport engine binary not found: {binary}")
            self.aether_binary = binary
            self.direct = binary is None
            if self.direct:
                self.log.warning(
                    "Upstream transport engine binary not found; running direct baseline "
                    "probes (lab/CI mode). Set EGRESSPULSE_AETHER or --aether to enable "
                    "transport sessions."
                )

    # -- setup helpers -------------------------------------------------------

    def _resolve_profiles(self) -> list[ProbeProfile]:
        custom: list[ProbeProfile] = []
        if self.config.profiles_file:
            try:
                custom = load_profiles(Path(self.config.profiles_file))
            except (OSError, ValueError, ProfileError) as exc:
                raise ConfigError(f"could not load profiles file: {exc}") from exc
        names = tuple(self.config.profiles) or DEFAULT_PROFILE_NAMES
        if custom and names == DEFAULT_PROFILE_NAMES:
            # A profiles file without an explicit --profiles selection replaces
            # the shipped presets with the profiles from the file.
            names = tuple(profile.name for profile in custom)
        try:
            profiles = resolve_profiles(names, custom=custom)
        except ProfileError as exc:
            raise ConfigError(str(exc)) from exc
        return [self._apply_overrides(profile) for profile in profiles]

    def _apply_overrides(self, profile: ProbeProfile) -> ProbeProfile:
        overrides: dict[str, Any] = {
            "download_bytes": int(self.config.download_bytes),
            "upload_bytes": int(self.config.upload_bytes),
            "inner_mtu": int(self.config.inner_mtu),
        }
        if self.config.targets:
            overrides["targets"] = tuple(self.config.targets)
        if self.config.speed_target is not None:
            overrides["speed_target"] = self.config.speed_target or None
        if profile.nat64 is not None:
            overrides["nat64"] = self.config.nat64
        if self.config.expected_region is not None:
            overrides["expected_region"] = self.config.expected_region
        try:
            return profile.with_overrides(**overrides)
        except (ProfileError, ValueError) as exc:
            raise ConfigError(f"invalid profile override for {profile.name}: {exc}") from exc

    @property
    def mode(self) -> str:
        return "direct" if self.direct else "transport"

    def _sequence(self, profile: ProbeProfile) -> list[str]:
        return transport_sequence(profile, self.config.transport)

    # -- default collaborators ----------------------------------------------

    def _default_session_factory(
        self, profile: ProbeProfile, transport: str, host: str, port: int
    ) -> SessionLike:
        if self.aether_binary is None:  # pragma: no cover - guarded by self.direct
            raise StartError("transport engine binary is not configured")
        plan = build_launch_plan(
            self.aether_binary,
            profile,
            host,
            port,
            scan_mode=self.config.scan_mode,
            ip_version=self.config.ip_version,
            transport=transport,
        )
        log_launch_plan(self.log, plan, prefix=f"Launch plan [{profile.name}]")
        return TransportSession(
            plan.command,
            host,
            port,
            self.config.work_dir / profile.name,
            self.log,
            startup_timeout=self.config.startup_timeout,
            transport_timeout=self.config.transport_timeout,
            extra_env=plan.env,
            health_timeout=self.config.health_timeout,
        )

    def _make_session(
        self, profile: ProbeProfile, transport: str, host: str, port: int
    ) -> SessionLike:
        if self._session_factory_override is not None:
            return self._session_factory_override(profile, transport, host, port)
        return self._default_session_factory(profile, transport, host, port)

    # -- transport lifecycle -------------------------------------------------

    def _ensure_bridge(self, state: _ProfileState, host: str, port: int) -> None:
        if not self.config.lab_bridge or state.bridge is not None:
            return
        if state.index != 0:
            return
        try:
            bridge = LabBridge(
                host,
                port,
                self.log,
                listen_host="127.0.0.1",
                listen_port=int(self.config.lab_bridge_port or 0),
            )
            bridge.start()
            state.bridge = bridge
        except Exception as exc:
            self.log.warning("Lab bridge could not be started: %s", exc)

    def _teardown(self, state: _ProfileState) -> None:
        bridge, state.bridge = state.bridge, None
        if bridge is not None:
            try:
                bridge.stop()
            except Exception as exc:  # pragma: no cover - defensive
                self.log.debug("Lab bridge stop failed: %s", exc)
        session, state.session = state.session, None
        state.active_transport = None
        if session is not None:
            try:
                session.stop()
            except Exception as exc:  # pragma: no cover - defensive
                self.log.warning("Transport stop failed for %s: %s", state.profile.name, exc)

    def close(self) -> None:
        for state in self.states.values():
            self._teardown(state)

    # -- probing -------------------------------------------------------------

    def _failure_result(
        self, profile: ProbeProfile, transport: str, error: str
    ) -> ProbeResult:
        now = time.time()
        return ProbeResult(
            profile=profile.name,
            transport=transport,
            target=profile.targets[0],
            success=False,
            rtt_ms=None,
            tls_ms=None,
            download_mbps=None,
            upload_mbps=None,
            duration_ms=0.0,
            targets=[
                TargetProbe(target=url, success=False, error=error)
                for url in profile.targets
            ],
            speed_target=profile.speed_target,
            error=error,
            expected_region=profile.expected_region,
            started_at=now,
            finished_at=now,
        )

    def _finish(self, result: ProbeResult) -> ProbeResult:
        self.metrics.record_probe(result)
        level = logging.INFO if result.success else logging.WARNING
        self.log.log(
            level,
            format_result_line(result),
            extra={
                "event": "probe",
                "profile": result.profile,
                "target": result.target,
                "transport": result.transport,
            },
        )
        self._report(result)
        return result

    def _report(self, result: ProbeResult) -> None:
        base = (self.config.api_url or "").strip().rstrip("/")
        if not base:
            return
        endpoint = f"{base}/api/v1/results"
        payload = json.dumps(result.to_dict(), ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            endpoint,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=5.0) as response:
                response.read()
        except Exception as exc:
            self.log.debug("Could not report probe result to the API: %s", exc)

    def _call_probe(
        self,
        profile: ProbeProfile,
        *,
        socks_host: str | None,
        socks_port: int | None,
        direct: bool,
        transport: str,
    ) -> ProbeResult:
        return self.probe_fn(
            profile,
            socks_host=socks_host or "127.0.0.1",
            socks_port=socks_port,
            timeout=self.config.timeout,
            download_bytes=int(self.config.download_bytes),
            upload_bytes=int(self.config.upload_bytes),
            direct=direct,
            transport=transport,
        )

    def probe_profile(self, name: str) -> ProbeResult:
        """Probe one profile, managing its transport and fallback."""
        state = self.states[name]
        profile = state.profile

        if self.direct:
            result = self._call_probe(
                profile,
                socks_host=None,
                socks_port=None,
                direct=True,
                transport="direct",
            )
            return self._finish(result)

        sequence = self._sequence(profile)
        host = self.config.bind_host
        port = self.config.port_for(state.index)
        while True:
            transport = sequence[min(state.transport_index, len(sequence) - 1)]
            session = state.session
            if session is None or state.active_transport != transport or not session.is_alive():
                if session is not None:
                    self._teardown(state)
                self.log.info(
                    "Starting %s transport for profile %s on %s:%d",
                    transport.upper(),
                    profile.name,
                    host,
                    port,
                    extra={
                        "event": "transport_start",
                        "profile": profile.name,
                        "transport": transport,
                    },
                )
                try:
                    session = self._make_session(profile, transport, host, port)
                    state.session = session
                    state.active_transport = transport
                    session.start()
                    outcome, reason = session.wait_status(
                        early_timeout=self.config.fallback_timeout
                    )
                except StartError as exc:
                    outcome, reason = "error", str(exc)
                except Exception as exc:
                    outcome, reason = "error", str(exc)

                if outcome != "active":
                    if outcome != "unconfirmed":
                        self.log.warning(
                            "Transport %s for profile %s is unavailable: %s",
                            transport.upper(),
                            profile.name,
                            reason or outcome,
                            extra={
                                "event": "transport_unavailable",
                                "profile": profile.name,
                                "transport": transport,
                            },
                        )
                        self._teardown(state)
                        if state.transport_index + 1 < len(sequence):
                            state.transport_index += 1
                            self.metrics.record_fallback(
                                profile.name, profile.targets[0], transport
                            )
                            self.log.warning(
                                "Falling back to %s for profile %s",
                                sequence[state.transport_index].upper(),
                                profile.name,
                                extra={
                                    "event": "transport_fallback",
                                    "profile": profile.name,
                                    "transport": transport,
                                },
                            )
                            continue
                        return self._finish(
                            self._failure_result(
                                profile,
                                transport,
                                reason or f"transport {outcome}",
                            )
                        )
                    self.log.warning(
                        "Transport %s for profile %s is open but not confirmed (%s); "
                        "probing anyway",
                        transport.upper(),
                        profile.name,
                        reason or outcome,
                        extra={
                            "event": "transport_unconfirmed",
                            "profile": profile.name,
                            "transport": transport,
                        },
                    )
                else:
                    self.log.info(
                        "Transport %s is active for profile %s",
                        transport.upper(),
                        profile.name,
                        extra={
                            "event": "transport_active",
                            "profile": profile.name,
                            "transport": transport,
                        },
                    )
                    self._ensure_bridge(state, host, port)

            result = self._call_probe(
                profile,
                socks_host=host,
                socks_port=port,
                direct=False,
                transport=transport,
            )
            if result.success or state.transport_index + 1 >= len(sequence):
                return self._finish(result)

            # The failed attempt is a real probe result: publish its metrics,
            # log line and API report before switching transports.
            self._finish(result)
            next_transport = sequence[state.transport_index + 1]
            self.log.warning(
                "Probe failed over %s for profile %s (%s); falling back to %s",
                transport.upper(),
                profile.name,
                result.error,
                next_transport.upper(),
                extra={
                    "event": "transport_fallback",
                    "profile": profile.name,
                    "transport": transport,
                },
            )
            self._teardown(state)
            state.transport_index += 1
            self.metrics.record_fallback(profile.name, profile.targets[0], transport)

    def run_cycle(self) -> list[ProbeResult]:
        """Probe every selected profile once."""
        results: list[ProbeResult] = []
        for profile in self.profiles:
            try:
                results.append(self.probe_profile(profile.name))
            except Exception as exc:  # keep the runner alive
                self.log.exception(
                    "Probe cycle failed for profile %s: %s",
                    profile.name,
                    exc,
                    extra={"event": "probe_error", "profile": profile.name},
                )
                result = self._failure_result(
                    profile,
                    "direct" if self.direct else (self.states[profile.name].active_transport or profile.transport),
                    f"probe cycle error: {exc}",
                )
                results.append(self._finish(result))
        return results

    def run_forever(self, stop_event: threading.Event | None = None) -> None:
        """Run probe cycles until ``stop_event`` is set."""
        stop = stop_event or threading.Event()
        interval = max(1.0, float(self.config.interval))
        while not stop.is_set():
            started = time.monotonic()
            self.run_cycle()
            elapsed = time.monotonic() - started
            stop.wait(max(0.0, interval - elapsed))

    def describe(self) -> dict[str, Any]:
        """Small JSON-friendly summary used by the startup banner."""
        return {
            "mode": self.mode,
            "aether_binary": str(self.aether_binary) if self.aether_binary else None,
            "profiles": [profile.name for profile in self.profiles],
            "metrics": f"{self.config.metrics_host}:{self.config.metrics_port}",
            "lab_bridge": bool(self.config.lab_bridge),
            "api_url": self.config.api_url or None,
        }


def iter_profile_names(profiles: Iterable[ProbeProfile]) -> list[str]:
    return [profile.name for profile in profiles]
