"""CLI entry points: agent, probe, profiles, version and dispatcher."""

from __future__ import annotations

import json
import logging

import pytest

from egresspulse.__main__ import main as dispatch_main
from egresspulse.agent import (
    _agent_config_from_args,
    _agent_parser,
    probe_main,
    profiles_main,
    version_main,
)
from egresspulse.agent import main as agent_main
from egresspulse.constants import VERSION

from .helpers import HttpOrigin, RelaySocksServer


@pytest.fixture()
def origin():
    server = HttpOrigin()
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture()
def relay():
    server = RelaySocksServer()
    server.start()
    try:
        yield server
    finally:
        server.stop()


def _reset_egress_logger() -> None:
    logger = logging.getLogger("egresspulse")
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass


def test_profiles_main_text(capsys):
    assert profiles_main([]) == 0
    output = capsys.readouterr().out
    assert "http2-probe" in output
    assert "http3-probe" in output
    assert "nat64-transition" in output
    assert "[--masque --h2]" in output
    assert "[--gool]" in output
    assert "nat64=GB" in output


def test_profiles_main_json(capsys):
    assert profiles_main(["--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert [item["name"] for item in data] == ["http2-probe", "http3-probe", "nat64-transition"]
    assert data[0]["aether_args"] == ["--masque", "--h2"]
    assert data[2]["nat64"] == "GB"
    assert data[2]["inner_mtu"] == 1280


def test_version_main(capsys):
    assert version_main([]) == 0
    assert capsys.readouterr().out.strip() == f"egresspulse-agent {VERSION}"


def test_dispatch_main(capsys):
    assert dispatch_main(["version"]) == 0
    assert VERSION in capsys.readouterr().out
    assert dispatch_main(["profiles", "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 3
    with pytest.raises(SystemExit) as exc_info:
        dispatch_main(["agent", "--help"])
    assert exc_info.value.code == 0
    assert "usage: egresspulse agent" in capsys.readouterr().out


def test_probe_main_direct_json(origin, capsys):
    code = probe_main(
        [
            "--profile",
            "http2-probe",
            "--target",
            f"{origin.base_url}/trace",
            "--speed-target",
            "none",
            "--json",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["profile"] == "http2-probe"
    assert payload["transport"] == "direct"
    assert payload["success"] is True
    assert payload["targets"][0]["fields"]["loc"] == "GB"
    assert payload["download_mbps"] is None


def test_probe_main_direct_text(origin, capsys):
    code = probe_main(
        [
            "--profile",
            "http3-probe",
            "--target",
            f"{origin.base_url}/trace",
            "--speed-target",
            "none",
        ]
    )
    assert code == 0
    output = capsys.readouterr().out
    assert "profile=http3-probe" in output
    assert "status=ok" in output


def test_probe_main_via_socks(origin, relay, capsys):
    code = probe_main(
        [
            "--profile",
            "http3-probe",
            "--target",
            f"{origin.base_url}/trace",
            "--speed-target",
            "none",
            "--socks",
            f"127.0.0.1:{relay.port}",
            "--json",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["transport"] == "h3"
    assert payload["success"] is True
    assert relay.connections >= 1


def test_probe_main_failure_exit_code(origin, capsys):
    code = probe_main(
        [
            "--profile",
            "http2-probe",
            "--target",
            f"{origin.base_url}/status/500",
            "--speed-target",
            "none",
        ]
    )
    assert code == 1
    assert "status=FAIL" in capsys.readouterr().out


def test_probe_main_invalid_arguments(capsys):
    assert probe_main(["--profile", "missing-profile"]) == 2
    assert "unknown profile" in capsys.readouterr().err
    assert probe_main(["--profile", "http2-probe", "--socks", "bad"]) == 2
    assert "invalid host:port" in capsys.readouterr().err


def test_agent_main_reports_configuration_error(capsys):
    code = agent_main(["--inner-mtu", "10", "--once", "--direct"])
    assert code == 2
    assert "configuration error" in capsys.readouterr().err


def test_agent_main_reports_missing_binary(capsys, tmp_path):
    code = agent_main(
        [
            "--profiles",
            "http2-probe",
            "--aether",
            str(tmp_path / "missing-aether"),
            "--once",
            "--metrics-port",
            "0",
            "--data-dir",
            str(tmp_path),
        ]
    )
    assert code == 2
    assert "transport engine binary not found" in capsys.readouterr().err


def test_agent_main_once_direct_cycle(origin, tmp_path, capsys):
    try:
        code = agent_main(
            [
                "--profiles",
                "http2-probe",
                "--target",
                f"{origin.base_url}/trace",
                "--speed-target",
                "none",
                "--metrics-port",
                "0",
                "--metrics-host",
                "127.0.0.1",
                "--direct",
                "--once",
                "--interval",
                "30",
                "--data-dir",
                str(tmp_path),
            ]
        )
        assert code == 0
        log_file = tmp_path / "egresspulse.log"
        assert log_file.is_file()
        text = log_file.read_text(encoding="utf-8")
        assert "EgressPulse Agent 1.0.0 starting" in text
        assert "mode=direct" in text
        assert "http2-probe" in text
        assert "status=ok" in text
        assert "Single cycle finished: 1 probe(s), 0 failed" in text
    finally:
        _reset_egress_logger()
    captured = capsys.readouterr()
    assert "status=ok" in captured.err or "status=ok" in captured.out


def test_agent_main_once_failed_probe_exit_code(origin, tmp_path, capsys):
    try:
        code = agent_main(
            [
                "--profiles",
                "http2-probe",
                "--target",
                f"{origin.base_url}/status/500",
                "--speed-target",
                "none",
                "--metrics-port",
                "0",
                "--metrics-host",
                "127.0.0.1",
                "--direct",
                "--once",
                "--data-dir",
                str(tmp_path),
            ]
        )
        assert code == 1
        text = (tmp_path / "egresspulse.log").read_text(encoding="utf-8")
        assert "status=FAIL" in text
        assert "1 failed" in text
    finally:
        _reset_egress_logger()


def test_agent_main_once_json_logs(origin, tmp_path, capsys):
    try:
        code = agent_main(
            [
                "--profiles",
                "http2-probe",
                "--target",
                f"{origin.base_url}/trace",
                "--speed-target",
                "none",
                "--metrics-port",
                "0",
                "--metrics-host",
                "127.0.0.1",
                "--direct",
                "--once",
                "--data-dir",
                str(tmp_path),
                "--log-format",
                "json",
            ]
        )
        assert code == 0
        lines = [
            line
            for line in (tmp_path / "egresspulse.log").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        records = [json.loads(line) for line in lines]
        assert any(record["message"].startswith("EgressPulse Agent 1.0.0") for record in records)
        probe_records = [record for record in records if record.get("event") == "probe"]
        assert len(probe_records) == 1
        assert probe_records[0]["profile"] == "http2-probe"
        assert probe_records[0]["transport"] == "direct"
        assert probe_records[0]["target"] == f"{origin.base_url}/trace"
        assert probe_records[0]["level"] == "info"
    finally:
        _reset_egress_logger()


def test_agent_parser_reads_environment_defaults(monkeypatch):
    monkeypatch.setenv("EGRESSPULSE_METRICS_PORT", "9300")
    monkeypatch.setenv("EGRESSPULSE_TARGETS", "http://127.0.0.1:1234/trace")
    monkeypatch.setenv("EGRESSPULSE_DIRECT", "true")
    parser = _agent_parser()
    args = parser.parse_args(["--once"])
    config = _agent_config_from_args(args)
    assert config.metrics_port == 9300
    assert config.targets == ("http://127.0.0.1:1234/trace",)
    assert config.direct is True
    assert config.once is True


def test_agent_parser_overrides():
    parser = _agent_parser()
    args = parser.parse_args(
        [
            "--profiles",
            "http2-probe,nat64-transition",
            "--target",
            "http://127.0.0.1:1/a",
            "--target",
            "http://127.0.0.1:1/b",
            "--speed-target",
            "none",
            "--metrics-port",
            "9101",
            "--expose-socks",
            "127.0.0.1:1900",
            "--lab-bridge",
            "--interval",
            "45",
            "--transport",
            "h2",
            "--nat64",
            "nl",
            "--inner-mtu",
            "1300",
            "--expected-region",
            "gb",
            "--api-url",
            "http://127.0.0.1:8080",
            "--debug",
        ]
    )
    config = _agent_config_from_args(args)
    assert config.profiles == ("http2-probe", "nat64-transition")
    assert config.targets == ("http://127.0.0.1:1/a", "http://127.0.0.1:1/b")
    assert config.speed_target == ""  # "none" disables throughput probes
    assert config.metrics_port == 9101
    assert (config.bind_host, config.bind_port) == ("127.0.0.1", 1900)
    assert config.lab_bridge is True
    assert config.interval == 45.0
    assert config.transport == "h2"
    assert config.nat64 == "NL"
    assert config.inner_mtu == 1300
    assert config.expected_region == "GB"
    assert config.api_url == "http://127.0.0.1:8080"
    assert config.debug is True
