"""ProbeRunner: transport lifecycle, H3->H2 fallback, metrics and reporting."""

from __future__ import annotations

import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from egresspulse import runner as runner_module
from egresspulse.config import AgentConfig, ConfigError
from egresspulse.constants import (
    METRIC_DOWNLOAD,
    METRIC_PROBES,
    METRIC_RTT,
    METRIC_SUCCESS,
    METRIC_TLS,
    METRIC_UPLOAD,
)
from egresspulse.metrics import EgressMetrics
from egresspulse.probe import ProbeResult, TargetProbe
from egresspulse.profiles import DEFAULT_PROFILE_NAMES, ProbeProfile, dump_profiles
from egresspulse.runner import ProbeRunner, resolve_aether_binary
from egresspulse.transport import StartError

from .helpers import TRACE_BODY, HttpOrigin, RelaySocksServer

LOGGER = logging.getLogger("test.runner")
TARGET = "https://www.cloudflare.com/cdn-cgi/trace"


@pytest.fixture(autouse=True)
def _fake_engine_binary(tmp_path, monkeypatch):
    """Resolve a transport-mode binary unless a test overrides the lookup."""
    binary = tmp_path / "aether"
    binary.write_bytes(b"fake-engine")
    monkeypatch.setattr(
        runner_module.shutil,
        "which",
        lambda name: str(binary) if name in ("aether", "aether.exe") else None,
    )
    return binary


class FakeSession:
    """In-memory stand-in for TransportSession."""

    def __init__(
        self,
        profile: ProbeProfile,
        transport: str,
        host: str,
        port: int,
        *,
        outcome: str = "active",
        reason: str | None = None,
        start_error: str | None = None,
    ) -> None:
        self.profile = profile
        self.transport = transport
        self.host = host
        self.port = port
        self.outcome = outcome
        self.reason = reason
        self.start_error = start_error
        self.started = False
        self.stopped = False
        self.alive = False
        self.wait_calls: list[float | None] = []

    def start(self) -> None:
        if self.start_error:
            raise StartError(self.start_error)
        self.started = True
        self.alive = True

    def wait_status(self, progress=None, should_cancel=None, early_timeout=None, abort_check=None):
        self.wait_calls.append(early_timeout)
        if self.outcome == "raise":
            raise StartError(self.reason or "wait failed")
        if self.outcome == "active":
            return "active", None
        return self.outcome, self.reason

    def stop(self, grace: float = 6.0) -> None:
        self.stopped = True
        self.alive = False

    def is_alive(self) -> bool:
        return self.alive


class FakeSessions:
    def __init__(self, behaviors: dict[tuple[str, str], dict[str, Any]] | None = None) -> None:
        self.behaviors = behaviors or {}
        self.created: list[FakeSession] = []

    def __call__(self, profile, transport, host, port) -> FakeSession:
        spec = dict(self.behaviors.get((profile.name, transport), {}))
        session = FakeSession(profile, transport, host, port, **spec)
        self.created.append(session)
        return session

    @property
    def transports(self) -> list[str]:
        return [session.transport for session in self.created]


class FakeProbe:
    """Deterministic probe function: outcomes keyed by (profile, transport)."""

    def __init__(self, outcomes: dict[tuple[str, str], Any] | None = None) -> None:
        self.outcomes = dict(outcomes or {})
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self,
        profile: ProbeProfile,
        *,
        socks_host: str,
        socks_port: int | None,
        timeout: float,
        download_bytes: int,
        upload_bytes: int,
        direct: bool,
        transport: str,
    ) -> ProbeResult:
        self.calls.append(
            {
                "profile": profile.name,
                "socks_host": socks_host,
                "socks_port": socks_port,
                "timeout": timeout,
                "download_bytes": download_bytes,
                "upload_bytes": upload_bytes,
                "direct": direct,
                "transport": transport,
            }
        )
        key = (profile.name, transport)
        outcome = self.outcomes.get(key, True)
        if isinstance(outcome, list):
            outcome = outcome.pop(0) if outcome else True
        if isinstance(outcome, Exception):
            raise outcome
        ok = bool(outcome)
        now = time.time()
        return ProbeResult(
            profile=profile.name,
            transport=transport,
            target=profile.targets[0],
            success=ok,
            rtt_ms=12.5 if ok else None,
            tls_ms=7.5 if ok else None,
            download_mbps=25.0 if ok else None,
            upload_mbps=5.0 if ok else None,
            duration_ms=250.0,
            targets=[
                TargetProbe(
                    target=url,
                    success=ok,
                    rtt_ms=12.5 if ok else None,
                    tls_ms=7.5 if ok else None,
                    error=None if ok else "probe failed",
                )
                for url in profile.targets
            ],
            speed_target=profile.speed_target,
            error=None if ok else "probe failed",
            expected_region=profile.expected_region,
            started_at=now,
            finished_at=now,
        )


def _config(**overrides) -> AgentConfig:
    defaults: dict[str, Any] = {
        "profiles": ("http3-probe",),
        "targets": (TARGET,),
        "metrics_port": 0,
        "bind_port": 19100,
        "interval": 30.0,
        "fallback_timeout": 3.0,
    }
    defaults.update(overrides)
    return AgentConfig(**defaults)


def _text(metrics: EgressMetrics) -> str:
    return metrics.registry.render()


# ---------------------------------------------------------------------------
# Binary resolution and direct mode
# ---------------------------------------------------------------------------


def test_missing_explicit_aether_binary_raises():
    with pytest.raises(ConfigError, match="not found"):
        ProbeRunner(_config(aether_path="/definitely/missing/aether"), LOGGER, EgressMetrics())


def test_resolve_aether_binary_explicit_and_path(tmp_path, monkeypatch):
    binary = tmp_path / "aether"
    binary.write_bytes(b"fake")
    assert resolve_aether_binary(AgentConfig(aether_path=str(binary))) == binary
    with pytest.raises(ConfigError):
        resolve_aether_binary(AgentConfig(aether_path=str(tmp_path / "missing")))
    monkeypatch.setattr(runner_module.shutil, "which", lambda name: None)
    monkeypatch.delenv("AETHER_BINARY", raising=False)
    assert resolve_aether_binary(AgentConfig()) is None
    monkeypatch.setattr(runner_module.shutil, "which", lambda name: str(binary) if name == "aether" else None)
    assert resolve_aether_binary(AgentConfig()) == binary


def test_container_binary_hint_is_soft(tmp_path, monkeypatch):
    binary = tmp_path / "aether"
    binary.write_bytes(b"fake")
    monkeypatch.setattr(runner_module.shutil, "which", lambda name: None)
    monkeypatch.setenv("AETHER_BINARY", str(binary))
    assert resolve_aether_binary(AgentConfig()) == binary
    # A stale container hint must not break direct baseline mode.
    monkeypatch.setenv("AETHER_BINARY", str(tmp_path / "missing"))
    assert resolve_aether_binary(AgentConfig()) is None
    # An explicit --aether path stays strict even when the hint exists.
    monkeypatch.setenv("AETHER_BINARY", str(binary))
    with pytest.raises(ConfigError):
        resolve_aether_binary(AgentConfig(aether_path=str(tmp_path / "missing")))


def test_explicit_binary_selects_transport_mode(tmp_path):
    binary = tmp_path / "aether"
    binary.write_bytes(b"fake")
    runner = ProbeRunner(
        _config(),
        LOGGER,
        EgressMetrics(),
        session_factory=FakeSessions(),
        probe_fn=FakeProbe(),
        aether_binary=binary,
    )
    assert runner.mode == "transport"
    assert runner.direct is False
    assert runner.aether_binary == binary


def test_missing_engine_binary_runs_direct_baseline(monkeypatch):
    monkeypatch.setattr(runner_module.shutil, "which", lambda name: None)
    metrics = EgressMetrics()
    sessions = FakeSessions()
    probe = FakeProbe()
    runner = ProbeRunner(
        _config(profiles=("http2-probe",)), LOGGER, metrics, session_factory=sessions, probe_fn=probe
    )
    assert runner.direct is True
    assert runner.mode == "direct"
    results = runner.run_cycle()
    assert [item.success for item in results] == [True]
    assert sessions.created == []
    assert probe.calls[0]["direct"] is True
    assert probe.calls[0]["transport"] == "direct"
    assert probe.calls[0]["socks_port"] is None
    text = _text(metrics)
    labels = 'profile="http2-probe",target="www.cloudflare.com",transport="direct"'
    assert f"egresspulse_probe_success{{{labels}}} 1" in text
    assert f"egresspulse_probe_rtt_ms{{{labels}}} 12.5" in text


def test_direct_flag_forces_direct_mode_even_with_binary(tmp_path):
    binary = tmp_path / "aether"
    binary.write_bytes(b"fake")
    runner = ProbeRunner(
        _config(direct=True),
        LOGGER,
        EgressMetrics(),
        session_factory=FakeSessions(),
        probe_fn=FakeProbe(),
        aether_binary=binary,
    )
    assert runner.direct is True


# ---------------------------------------------------------------------------
# Transport sessions
# ---------------------------------------------------------------------------


def test_session_is_started_once_and_reused():
    metrics = EgressMetrics()
    sessions = FakeSessions()
    probe = FakeProbe()
    runner = ProbeRunner(_config(), LOGGER, metrics, session_factory=sessions, probe_fn=probe)
    first = runner.run_cycle()
    second = runner.run_cycle()
    assert first[0].success and second[0].success
    assert sessions.transports == ["h3"]
    assert sessions.created[0].wait_calls == [3.0]
    assert len(probe.calls) == 2
    for call in probe.calls:
        assert call["socks_host"] == "127.0.0.1"
        assert call["socks_port"] == 19100
        assert call["direct"] is False
        assert call["transport"] == "h3"
    assert sessions.created[0].stopped is False
    runner.close()
    assert sessions.created[0].stopped is True


def test_profile_port_offsets_follow_selection_order():
    config = _config(profiles=("http2-probe", "http3-probe"))
    sessions = FakeSessions()
    runner = ProbeRunner(
        config, LOGGER, EgressMetrics(), session_factory=sessions, probe_fn=FakeProbe()
    )
    runner.run_cycle()
    ports = {session.profile.name: session.port for session in sessions.created}
    assert ports == {"http2-probe": 19100, "http3-probe": 19101}
    assert sessions.transports == ["h2", "h3"]


def test_dead_session_is_restarted():
    sessions = FakeSessions()
    runner = ProbeRunner(
        _config(), LOGGER, EgressMetrics(), session_factory=sessions, probe_fn=FakeProbe()
    )
    runner.run_cycle()
    sessions.created[0].alive = False
    runner.run_cycle()
    assert sessions.transports == ["h3", "h3"]
    assert sessions.created[0].stopped is True
    runner.close()


def test_h3_unavailable_falls_back_to_h2():
    metrics = EgressMetrics()
    sessions = FakeSessions(
        {("http3-probe", "h3"): {"outcome": "early_timeout", "reason": "transport not confirmed"}}
    )
    probe = FakeProbe()
    runner = ProbeRunner(_config(), LOGGER, metrics, session_factory=sessions, probe_fn=probe)
    results = runner.run_cycle()
    result = results[0]
    assert result.success is True
    assert result.transport == "h2"
    assert sessions.transports == ["h3", "h2"]
    assert sessions.created[0].stopped is True
    assert sessions.created[1].started is True
    assert probe.calls[0]["transport"] == "h2"
    text = _text(metrics)
    labels = 'profile="http3-probe",target="www.cloudflare.com",transport="h3"'
    assert f"egresspulse_h2_h3_fallback_total{{{labels}}} 1" in text
    assert 'egresspulse_probe_success{profile="http3-probe",target="www.cloudflare.com",transport="h2"} 1' in text
    assert 'egresspulse_probes_total{profile="http3-probe",result="success"} 1' in text

    # The profile stays on HTTP/2 on the next cycle without counting another fallback.
    runner.run_cycle()
    assert sessions.transports == ["h3", "h2"]
    assert metrics.fallback.get(profile="http3-probe", target="www.cloudflare.com", transport="h3") == 1.0
    runner.close()


def test_h3_start_error_falls_back_to_h2():
    metrics = EgressMetrics()
    sessions = FakeSessions({("http3-probe", "h3"): {"start_error": "engine binary not found"}})
    runner = ProbeRunner(
        _config(), LOGGER, metrics, session_factory=sessions, probe_fn=FakeProbe()
    )
    result = runner.run_cycle()[0]
    assert result.success is True
    assert result.transport == "h2"
    assert sessions.transports == ["h3", "h2"]
    assert metrics.fallback.get(profile="http3-probe", target="www.cloudflare.com", transport="h3") == 1.0
    runner.close()


def test_h3_wait_status_exception_falls_back_to_h2():
    sessions = FakeSessions({("http3-probe", "h3"): {"outcome": "raise", "reason": "boom"}})
    runner = ProbeRunner(
        _config(), LOGGER, EgressMetrics(), session_factory=sessions, probe_fn=FakeProbe()
    )
    result = runner.run_cycle()[0]
    assert result.success is True and result.transport == "h2"
    assert sessions.transports == ["h3", "h2"]
    runner.close()


def test_runtime_probe_failure_over_h3_falls_back_to_h2():
    metrics = EgressMetrics()
    sessions = FakeSessions()
    probe = FakeProbe({("http3-probe", "h3"): False, ("http3-probe", "h2"): True})
    runner = ProbeRunner(_config(), LOGGER, metrics, session_factory=sessions, probe_fn=probe)
    result = runner.run_cycle()[0]
    assert result.success is True
    assert result.transport == "h2"
    assert [call["transport"] for call in probe.calls] == ["h3", "h2"]
    assert sessions.transports == ["h3", "h2"]
    assert sessions.created[0].stopped is True
    assert metrics.fallback.get(profile="http3-probe", target="www.cloudflare.com", transport="h3") == 1.0
    assert 'egresspulse_probes_total{profile="http3-probe",result="failure"} 1' in _text(metrics)

    runner.run_cycle()
    assert sessions.transports == ["h3", "h2"]  # h2 session reused
    assert [call["transport"] for call in probe.calls] == ["h3", "h2", "h2"]
    runner.close()


def test_fallback_probe_failure_is_reported_on_h2():
    metrics = EgressMetrics()
    sessions = FakeSessions()
    probe = FakeProbe({("http3-probe", "h3"): False, ("http3-probe", "h2"): False})
    runner = ProbeRunner(_config(), LOGGER, metrics, session_factory=sessions, probe_fn=probe)
    result = runner.run_cycle()[0]
    assert result.success is False
    assert result.transport == "h2"
    assert [call["transport"] for call in probe.calls] == ["h3", "h2"]
    text = _text(metrics)
    assert 'egresspulse_probe_success{profile="http3-probe",target="www.cloudflare.com",transport="h2"} 0' in text
    assert metrics.fallback.get(profile="http3-probe", target="www.cloudflare.com", transport="h3") == 1.0
    runner.close()


def test_transport_override_h3_disables_fallback():
    metrics = EgressMetrics()
    sessions = FakeSessions(
        {("http3-probe", "h3"): {"outcome": "early_timeout", "reason": "transport not confirmed"}}
    )
    probe = FakeProbe()
    runner = ProbeRunner(
        _config(transport="h3"), LOGGER, metrics, session_factory=sessions, probe_fn=probe
    )
    result = runner.run_cycle()[0]
    assert result.success is False
    assert result.transport == "h3"
    assert "transport not confirmed" in (result.error or "")
    assert sessions.transports == ["h3"]
    assert probe.calls == []
    text = _text(metrics)
    assert 'egresspulse_probe_success{profile="http3-probe",target="www.cloudflare.com",transport="h3"} 0' in text
    assert 'egresspulse_probes_total{profile="http3-probe",result="failure"} 1' in text
    assert "egresspulse_h2_h3_fallback_total{" not in text
    runner.close()


def test_http2_only_profile_failure_has_no_fallback():
    sessions = FakeSessions(
        {("http2-probe", "h2"): {"outcome": "early_timeout", "reason": "no route"}}
    )
    runner = ProbeRunner(
        _config(profiles=("http2-probe",), transport="h2"),
        LOGGER,
        EgressMetrics(),
        session_factory=sessions,
        probe_fn=FakeProbe(),
    )
    result = runner.run_cycle()[0]
    assert result.success is False
    assert result.transport == "h2"
    assert sessions.transports == ["h2"]
    assert result.targets and result.targets[0].success is False
    runner.close()


def test_unconfirmed_transport_is_still_probed():
    sessions = FakeSessions(
        {("http3-probe", "h3"): {"outcome": "unconfirmed", "reason": "port open, not confirmed"}}
    )
    runner = ProbeRunner(
        _config(), LOGGER, EgressMetrics(), session_factory=sessions, probe_fn=FakeProbe()
    )
    result = runner.run_cycle()[0]
    assert result.success is True
    assert result.transport == "h3"
    assert sessions.transports == ["h3"]
    assert sessions.created[0].stopped is False
    runner.close()


def test_cancelled_wait_is_treated_as_unavailable():
    sessions = FakeSessions({("http3-probe", "h3"): {"outcome": "cancelled"}})
    runner = ProbeRunner(
        _config(), LOGGER, EgressMetrics(), session_factory=sessions, probe_fn=FakeProbe()
    )
    result = runner.run_cycle()[0]
    assert result.transport == "h2"
    assert sessions.transports == ["h3", "h2"]
    runner.close()


def test_probe_exception_is_captured_in_failure_result():
    metrics = EgressMetrics()
    probe = FakeProbe({("http3-probe", "h3"): RuntimeError("boom")})
    runner = ProbeRunner(
        _config(), LOGGER, metrics, session_factory=FakeSessions(), probe_fn=probe
    )
    result = runner.run_cycle()[0]
    assert result.success is False
    assert "probe cycle error: boom" in (result.error or "")
    assert 'egresspulse_probe_success{profile="http3-probe",target="www.cloudflare.com",transport="h3"} 0' in _text(metrics)
    runner.close()


# ---------------------------------------------------------------------------
# Profile resolution and overrides
# ---------------------------------------------------------------------------


def test_profile_overrides_and_custom_file(tmp_path):
    custom = ProbeProfile(
        name="custom-probe",
        transport="h3",
        fallback="h2",
        nat64="GB",
        targets=("https://example.org/trace",),
    )
    path = tmp_path / "profiles.json"
    path.write_text(dump_profiles([custom]), encoding="utf-8")
    config = _config(
        profiles=("custom-probe",),
        profiles_file=str(path),
        targets=("http://127.0.0.1:9/override",),
        speed_target="none",
        inner_mtu=1300,
        nat64="NL",
        expected_region="de",
        download_bytes=111,
        upload_bytes=222,
    )
    runner = ProbeRunner(
        config, LOGGER, EgressMetrics(), session_factory=FakeSessions(), probe_fn=FakeProbe()
    )
    profile = runner.profiles[0]
    assert profile.name == "custom-probe"
    assert profile.targets == ("http://127.0.0.1:9/override",)
    assert profile.speed_target is None
    assert profile.inner_mtu == 1300
    assert profile.nat64 == "NL"
    assert profile.expected_region == "DE"
    assert profile.download_bytes == 111
    assert profile.upload_bytes == 222


def test_custom_file_replaces_default_selection_when_no_names_given(tmp_path):
    custom = ProbeProfile(name="file-probe", transport="h2", fallback=None)
    path = tmp_path / "profiles.json"
    path.write_text(dump_profiles([custom]), encoding="utf-8")
    runner = ProbeRunner(
        _config(profiles=DEFAULT_PROFILE_NAMES, profiles_file=str(path)),
        LOGGER,
        EgressMetrics(),
        session_factory=FakeSessions(),
        probe_fn=FakeProbe(),
    )
    assert [profile.name for profile in runner.profiles] == ["file-probe"]


def test_unknown_profile_and_missing_file_raise_config_error(tmp_path):
    with pytest.raises(ConfigError, match="unknown profile"):
        ProbeRunner(_config(profiles=("does-not-exist",)), LOGGER, EgressMetrics())
    with pytest.raises(ConfigError, match="profiles file"):
        ProbeRunner(_config(profiles_file=str(tmp_path / "missing.json")), LOGGER, EgressMetrics())


def test_http2_profile_keeps_speed_target_default_and_overrides_bytes():
    runner = ProbeRunner(
        _config(profiles=("http2-probe",), speed_target=None),
        LOGGER,
        EgressMetrics(),
        session_factory=FakeSessions(),
        probe_fn=FakeProbe(),
    )
    profile = runner.profiles[0]
    assert profile.speed_target == "https://speed.cloudflare.com"
    assert profile.targets == (TARGET,)


# ---------------------------------------------------------------------------
# Result reporting
# ---------------------------------------------------------------------------


class _CaptureHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        self.server.records.append(  # type: ignore[attr-defined]
            {"path": self.path, "content_type": self.headers.get("Content-Type"), "body": body}
        )
        self.send_response(202)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")


def _capture_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _CaptureHandler)
    server.records = []  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    thread.start()
    return server, thread


def test_results_are_reported_to_control_plane():
    server, thread = _capture_server()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}"
        runner = ProbeRunner(
            _config(api_url=url),
            LOGGER,
            EgressMetrics(),
            session_factory=FakeSessions(),
            probe_fn=FakeProbe(),
        )
        runner.run_cycle()
        runner.close()
        records = server.records  # type: ignore[attr-defined]
        assert len(records) == 1
        assert records[0]["path"] == "/api/v1/results"
        assert records[0]["content_type"] == "application/json"
        payload = json.loads(records[0]["body"])
        assert payload["profile"] == "http3-probe"
        assert payload["transport"] == "h3"
        assert payload["success"] is True
        assert payload["targets"][0]["rtt_ms"] == 12.5
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_reporting_failure_is_not_fatal():
    from .helpers import free_port

    runner = ProbeRunner(
        _config(api_url=f"http://127.0.0.1:{free_port()}"),
        LOGGER,
        EgressMetrics(),
        session_factory=FakeSessions(),
        probe_fn=FakeProbe(),
    )
    result = runner.run_cycle()[0]
    assert result.success is True
    runner.close()


# ---------------------------------------------------------------------------
# Lab bridge integration and loop control
# ---------------------------------------------------------------------------


def test_lab_bridge_is_started_only_when_enabled():
    origin = HttpOrigin()
    origin.start()
    relay = RelaySocksServer()
    relay.start()
    try:
        config = _config(
            profiles=("http2-probe",),
            targets=(f"{origin.base_url}/trace",),
            speed_target="none",
            bind_host="127.0.0.1",
            bind_port=relay.port,
            lab_bridge=True,
            lab_bridge_port=0,
        )
        runner = ProbeRunner(
            config, LOGGER, EgressMetrics(), session_factory=FakeSessions(), probe_fn=FakeProbe()
        )
        runner.run_cycle()
        state = runner.states["http2-probe"]
        assert state.bridge is not None
        bridge_port = state.bridge.port
        assert bridge_port > 0
        import socket

        with socket.create_connection(("127.0.0.1", bridge_port), timeout=5) as sock:
            sock.sendall(
                f"GET http://127.0.0.1:{origin.port}/trace HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{origin.port}\r\nConnection: close\r\n\r\n".encode()
            )
            response = bytearray()
            sock.settimeout(8.0)
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                response.extend(chunk)
        assert TRACE_BODY.encode() in bytes(response)
        runner.close()
        assert runner.states["http2-probe"].bridge is None
        assert state.session is None

        disabled = ProbeRunner(
            AgentConfig.from_dict({**config.to_dict(), "lab_bridge": False, "lab_bridge_port": 0}),
            LOGGER,
            EgressMetrics(),
            session_factory=FakeSessions(),
            probe_fn=FakeProbe(),
        )
        disabled.run_cycle()
        assert disabled.states["http2-probe"].bridge is None
        disabled.close()
    finally:
        origin.stop()
        relay.stop()


def test_run_forever_stops_when_event_is_set():
    stop = threading.Event()

    class _StoppingProbe(FakeProbe):
        def __call__(self, *args, **kwargs):
            result = super().__call__(*args, **kwargs)
            stop.set()
            return result

    runner = ProbeRunner(
        _config(interval=5.0),
        LOGGER,
        EgressMetrics(),
        session_factory=FakeSessions(),
        probe_fn=_StoppingProbe(),
    )
    started = time.monotonic()
    runner.run_forever(stop)
    assert time.monotonic() - started < 3.0
    runner.close()


def test_describe():
    runner = ProbeRunner(
        _config(profiles=("http2-probe", "nat64-transition")),
        LOGGER,
        EgressMetrics(),
        session_factory=FakeSessions(),
        probe_fn=FakeProbe(),
        direct=True,
    )
    summary = runner.describe()
    assert summary["mode"] == "direct"
    assert summary["profiles"] == ["http2-probe", "nat64-transition"]
    assert summary["aether_binary"] is None
    assert summary["lab_bridge"] is False


def test_metric_contract_names_present_in_runner_output():
    metrics = EgressMetrics()
    runner = ProbeRunner(
        _config(profiles=("http2-probe",), transport="h2"),
        LOGGER,
        metrics,
        session_factory=FakeSessions(),
        probe_fn=FakeProbe(),
    )
    runner.run_cycle()
    runner.close()
    text = _text(metrics)
    for name in (
        METRIC_RTT,
        METRIC_TLS,
        METRIC_DOWNLOAD,
        METRIC_UPLOAD,
        METRIC_SUCCESS,
        METRIC_PROBES,
    ):
        assert name in text
    assert "egresspulse_h2_h3_fallback_total{" not in text  # no fallback happened for an HTTP/2 profile
