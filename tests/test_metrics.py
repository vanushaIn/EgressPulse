"""Prometheus exposition, the EgressMetrics contract and the metrics server."""

from __future__ import annotations

import logging
import re
import urllib.error
import urllib.request

import pytest

from egresspulse.constants import (
    METRIC_DOWNLOAD,
    METRIC_FALLBACK,
    METRIC_GEO,
    METRIC_PROBES,
    METRIC_RTT,
    METRIC_SUCCESS,
    METRIC_TLS,
    METRIC_UPLOAD,
    VERSION,
)
from egresspulse.metrics import (
    CONTENT_TYPE,
    EgressMetrics,
    Metric,
    MetricsServer,
    Registry,
    _format_value,
)
from egresspulse.probe import ProbeResult, TargetProbe

SAMPLE_LINE = re.compile(
    r'^[a-zA-Z_:][a-zA-Z0-9_:]*(\{[a-zA-Z_][a-zA-Z0-9_]*="(?:[^"\\]|\\.)*"(,[a-zA-Z_][a-zA-Z0-9_]*="(?:[^"\\]|\\.)*")*\})? '
    r"(NaN|\+Inf|-Inf|-?\d+(\.\d+)?([eE][+-]?\d+)?)$"
)


def _assert_valid_exposition(text: str) -> None:
    assert text.endswith("\n")
    for line in text.splitlines():
        if line.startswith("#"):
            assert line.startswith("# HELP ") or line.startswith("# TYPE ")
            continue
        assert SAMPLE_LINE.match(line), f"invalid exposition line: {line!r}"


def _sample_result(*, success: bool = True, transport: str = "h3") -> ProbeResult:
    return ProbeResult(
        profile="http3-probe",
        transport=transport,
        target="https://www.cloudflare.com/cdn-cgi/trace",
        success=success,
        rtt_ms=42.5,
        tls_ms=18.25,
        download_mbps=25.5,
        upload_mbps=3.25,
        duration_ms=4200.0,
        targets=[
            TargetProbe(
                target="https://www.cloudflare.com/cdn-cgi/trace",
                success=success,
                status=200 if success else None,
                rtt_ms=42.5,
                tls_ms=18.25,
                fields={"loc": "GB"} if success else {},
                error=None if success else "timeout",
            ),
            TargetProbe(
                target="https://example.org/health",
                success=success,
                rtt_ms=55.0,
                tls_ms=21.0,
                error=None if success else "timeout",
            ),
        ],
        speed_target="https://speed.cloudflare.com",
        error=None if success else "timeout",
        expected_region="GB",
        observed_region="GB" if success else None,
        geo_match=True if success else False,
    )


def test_format_value():
    assert _format_value(1.0) == "1"
    assert _format_value(1.5) == "1.5"
    assert _format_value(float("nan")) == "NaN"
    assert _format_value(float("inf")) == "+Inf"
    assert _format_value(float("-inf")) == "-Inf"


def test_metric_render_escapes_labels_and_checks_names():
    registry = Registry()
    gauge = registry.gauge("demo_gauge", "A demo gauge.", ("profile", "target"))
    gauge.set(2.5, profile="http3-probe", target='weird "target"\\x\n')
    counter = registry.counter("demo_counter", "A demo counter.")
    counter.inc()
    counter.inc(2.0)
    text = registry.render()
    _assert_valid_exposition(text)
    assert '# HELP demo_gauge A demo gauge.' in text
    assert "# TYPE demo_gauge gauge" in text
    assert 'demo_gauge{profile="http3-probe",target="weird \\"target\\"\\\\x\\n"} 2.5' in text
    assert "demo_counter 3" in text
    with pytest.raises(ValueError):
        gauge.set(1.0, profile="only-one")
    with pytest.raises(ValueError):
        registry.gauge("demo_gauge", "duplicate")
    with pytest.raises(ValueError):
        Metric("bad", "help", "histogram")


def test_metric_get_and_remove():
    registry = Registry()
    gauge = registry.gauge("demo_gauge", "help")
    assert gauge.get() is None
    gauge.set(7)
    assert gauge.get() == 7.0
    gauge.remove()
    assert gauge.get() is None


def test_egress_metrics_exposes_required_metric_names_and_labels():
    metrics = EgressMetrics()
    metrics.record_probe(_sample_result())
    metrics.record_fallback("http3-probe", "https://www.cloudflare.com/cdn-cgi/trace", "h3")
    text = metrics.registry.render()
    _assert_valid_exposition(text)

    for name in (
        METRIC_RTT,
        METRIC_TLS,
        METRIC_DOWNLOAD,
        METRIC_UPLOAD,
        METRIC_SUCCESS,
        METRIC_FALLBACK,
        METRIC_GEO,
        METRIC_PROBES,
    ):
        assert f"# TYPE {name} " in text

    labels = 'profile="http3-probe",target="www.cloudflare.com",transport="h3"'
    assert f"egresspulse_probe_rtt_ms{{{labels}}} 42.5" in text
    assert f"egresspulse_tls_handshake_ms{{{labels}}} 18.25" in text
    assert f"egresspulse_probe_success{{{labels}}} 1" in text
    speed_labels = 'profile="http3-probe",target="speed.cloudflare.com",transport="h3"'
    assert f"egresspulse_download_mbps{{{speed_labels}}} 25.5" in text
    assert f"egresspulse_upload_mbps{{{speed_labels}}} 3.25" in text
    assert f"egresspulse_probe_rtt_ms{{{labels.replace('www.cloudflare.com', 'example.org')}}} 55" in text
    assert f"egresspulse_h2_h3_fallback_total{{{labels}}} 1" in text
    assert 'egresspulse_probes_total{profile="http3-probe",result="success"} 1' in text
    assert f'egresspulse_build_info{{version="{VERSION}"}} 1' in text
    assert (
        'egresspulse_geo_match{profile="http3-probe",expected_region="GB",observed_region="GB"} 1'
        in text
    )


def test_egress_metrics_records_failure_and_fallback():
    metrics = EgressMetrics()
    metrics.record_probe(_sample_result(success=False, transport="h2"))
    labels = 'profile="http3-probe",target="www.cloudflare.com",transport="h2"'
    text = metrics.registry.render()
    assert f"egresspulse_probe_success{{{labels}}} 0" in text
    assert 'egresspulse_probes_total{profile="http3-probe",result="failure"} 1' in text
    assert (
        'egresspulse_geo_match{profile="http3-probe",expected_region="GB",observed_region="unknown"} 0'
        in text
    )
    metrics.record_fallback("http3-probe", "https://www.cloudflare.com/cdn-cgi/trace")
    metrics.record_fallback("http3-probe", "https://www.cloudflare.com/cdn-cgi/trace")
    fallback = metrics.fallback.get(
        profile="http3-probe", target="www.cloudflare.com", transport="h3"
    )
    assert fallback == 2.0
    _assert_valid_exposition(metrics.registry.render())


def test_metrics_server_serves_metrics_health_and_404():
    metrics = EgressMetrics()
    metrics.record_probe(_sample_result())
    server = MetricsServer(
        metrics.registry, host="127.0.0.1", port=0, logger=logging.getLogger("test.metrics")
    )
    try:
        port = server.start()
        assert port > 0
        assert server.start() == port  # idempotent

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5) as response:
            body = response.read().decode("utf-8")
            assert response.status == 200
            assert response.headers["Content-Type"] == CONTENT_TYPE
        _assert_valid_exposition(body)
        assert "egresspulse_probe_rtt_ms{" in body

        for path in ("/healthz", "/readyz"):
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as response:
                assert response.status == 200
                assert response.read() == b"ok\n"

        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/metrics", method="HEAD"
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            assert response.status == 200
            assert response.read() == b""

        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/nope", timeout=5)
        assert exc_info.value.code == 404
    finally:
        server.stop()
        server.stop()  # idempotent
