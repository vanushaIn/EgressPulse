"""Transport command construction, capability adaptation and launch plans."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from egresspulse import transport
from egresspulse.profiles import PROFILE_PRESETS, ProbeProfile
from egresspulse.transport import (
    BinaryCapabilities,
    LaunchPlan,
    adapt_mtu_command,
    build_aether_command,
    build_launch_plan,
    clear_capabilities_cache,
    format_exit_code,
    log_launch_plan,
    probe_binary_capabilities,
    transport_sequence,
)

BINARY = Path("/opt/egresspulse/aether")


def test_http2_command_contains_h2_and_inner_mtu():
    profile = PROFILE_PRESETS["http2-probe"]
    command = build_aether_command(
        BINARY, profile.aether_args, "127.0.0.1", 1819, inner_mtu=profile.inner_mtu
    )
    assert command[:4] == [str(BINARY), "--masque", "--h2", "--inner-mtu"]
    assert command[4] == "1280"
    assert "--bind" in command and "127.0.0.1:1819" in command
    assert "--nat64" not in command
    assert "--balanced" in command
    assert "-4" in command


def test_nat64_command_contains_gool_nat64_and_mtu():
    profile = PROFILE_PRESETS["nat64-transition"]
    command = build_aether_command(
        BINARY,
        profile.aether_args,
        "127.0.0.1",
        1819,
        inner_mtu=profile.inner_mtu,
        nat64=profile.nat64,
    )
    assert command[1] == "--gool"
    assert command[command.index("--inner-mtu") + 1] == "1280"
    assert command[command.index("--nat64") + 1] == "GB"
    assert "--h2" not in command


def test_transport_override_rewrites_transport_flags():
    profile = PROFILE_PRESETS["http2-probe"]
    h3_command = build_aether_command(
        BINARY, profile.aether_args, "127.0.0.1", 1819, transport="h3"
    )
    assert "--h2" not in h3_command
    h3_profile = PROFILE_PRESETS["http3-probe"]
    h2_command = build_aether_command(
        BINARY, h3_profile.aether_args, "127.0.0.1", 1819, transport="h2"
    )
    assert h2_command.count("--h2") == 1


def test_command_includes_scan_ip_and_extra_args():
    command = build_aether_command(
        BINARY,
        ("--masque",),
        "::1",
        1900,
        scan_mode="turbo",
        ip_version="v6",
        extra_args=["--verbose"],
    )
    assert "::1" not in command  # IPv6 literals are bracketed in --bind
    assert "[::1]:1900" in command
    assert "--turbo" in command
    assert "-6" in command
    assert command[-1] == "--verbose"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"transport": "h4"},
        {"inner_mtu": 1000},
        {"inner_mtu": True},
        {"inner_mtu": "abc"},
        {"nat64": "DE"},
    ],
)
def test_command_rejects_invalid_values(kwargs):
    with pytest.raises(ValueError):
        build_aether_command(BINARY, ("--masque",), "127.0.0.1", 1819, **kwargs)


def test_adapt_mtu_command_uses_env_for_old_binary():
    caps = BinaryCapabilities(supports_inner_mtu=False, supports_nat64=True, probed=True)
    command = [str(BINARY), "--masque", "--inner-mtu", "1280", "--bind", "127.0.0.1:1819"]
    argv, env = adapt_mtu_command(command, caps, transport="h2")
    assert "--inner-mtu" not in argv
    assert "1280" not in argv
    assert env == {"AETHER_MASQUE_MTU": "1280", "AETHER_MASQUE_HTTP2": "1"}


def test_adapt_mtu_command_keeps_flag_for_new_binary():
    caps = BinaryCapabilities(supports_inner_mtu=True, supports_nat64=True, probed=True)
    command = [str(BINARY), "--masque", "--inner-mtu", "1280"]
    argv, env = adapt_mtu_command(command, caps, transport="h3")
    assert argv == command
    assert env == {"AETHER_MASQUE_HTTP2": "0"}


def test_adapt_mtu_command_without_mtu_or_transport():
    caps = BinaryCapabilities(supports_inner_mtu=False)
    argv, env = adapt_mtu_command([str(BINARY), "--masque"], caps)
    assert argv == [str(BINARY), "--masque"]
    assert env == {}


def test_launch_plan_for_legacy_binary_passes_mtu_through_env():
    profile = PROFILE_PRESETS["nat64-transition"]
    caps = BinaryCapabilities(supports_inner_mtu=False, supports_nat64=True, probed=True)
    plan = build_launch_plan(
        BINARY, profile, "127.0.0.1", 1819, transport="h3", capabilities=caps
    )
    assert "--inner-mtu" not in plan.command
    assert plan.command[plan.command.index("--nat64") + 1] == "GB"
    assert plan.env["AETHER_MASQUE_MTU"] == "1280"
    assert plan.env["AETHER_MASQUE_HTTP2"] == "0"
    assert plan.transport == "h3"
    assert plan.mtu == 1280
    assert plan.nat64 == "GB"
    assert any("AETHER_MASQUE_MTU" in note for note in plan.notes)
    assert "HTTP/3" in plan.transport_label
    assert "MTU=1280" in plan.describe()


def test_launch_plan_for_modern_binary_keeps_flag():
    profile = PROFILE_PRESETS["http2-probe"]
    caps = BinaryCapabilities(supports_inner_mtu=True, supports_nat64=True, probed=True)
    plan = build_launch_plan(
        BINARY, profile, "127.0.0.1", 1819, transport="h2", capabilities=caps
    )
    assert plan.command[plan.command.index("--inner-mtu") + 1] == "1280"
    assert "--h2" in plan.command
    assert plan.env == {"AETHER_MASQUE_HTTP2": "1"}
    assert plan.notes == []
    assert plan.transport == "h2"


def test_launch_plan_strips_nat64_when_unsupported():
    profile = PROFILE_PRESETS["nat64-transition"]
    caps = BinaryCapabilities(supports_inner_mtu=True, supports_nat64=False, probed=True)
    plan = build_launch_plan(
        BINARY, profile, "127.0.0.1", 1819, transport="h3", capabilities=caps
    )
    assert "--nat64" not in plan.command
    assert any("--nat64" in note for note in plan.notes)


def test_launch_plan_infers_transport_from_profile_args():
    profile = PROFILE_PRESETS["http2-probe"]
    caps = BinaryCapabilities(supports_inner_mtu=True, supports_nat64=True, probed=True)
    plan = build_launch_plan(BINARY, profile, "127.0.0.1", 1819, capabilities=caps)
    assert plan.transport == "h2"
    assert plan.env["AETHER_MASQUE_HTTP2"] == "1"
    assert plan.describe()


def test_launch_plan_applies_overrides():
    profile = PROFILE_PRESETS["nat64-transition"]
    caps = BinaryCapabilities(supports_inner_mtu=True, supports_nat64=True, probed=True)
    plan = build_launch_plan(
        BINARY,
        profile,
        "127.0.0.1",
        1819,
        transport="h3",
        inner_mtu=1300,
        nat64="nl",
        capabilities=caps,
    )
    assert plan.mtu == 1300
    assert plan.nat64 == "NL"
    assert plan.command[plan.command.index("--inner-mtu") + 1] == "1300"
    assert plan.command[plan.command.index("--nat64") + 1] == "NL"


def test_transport_sequence():
    h3 = PROFILE_PRESETS["http3-probe"]
    h2 = PROFILE_PRESETS["http2-probe"]
    nat = PROFILE_PRESETS["nat64-transition"]
    assert transport_sequence(h3) == ["h3", "h2"]
    assert transport_sequence(h3, "auto") == ["h3", "h2"]
    assert transport_sequence(h3, "h3") == ["h3"]
    assert transport_sequence(h3, "h2") == ["h2"]
    assert transport_sequence(h2) == ["h2"]
    assert transport_sequence(h2, "h3") == ["h3"]
    assert transport_sequence(nat) == ["h3", "h2"]
    no_fallback = ProbeProfile(name="h3-only", transport="h3", fallback=None)
    assert transport_sequence(no_fallback) == ["h3"]


def test_format_exit_code():
    assert format_exit_code(None) == "unknown"
    assert format_exit_code(0) == "0"
    assert format_exit_code(-15) == "signal 15"
    assert "0xC000013A" in format_exit_code(0xC000013A)
    assert "0xC0000005" in format_exit_code(0xC0000005)


def test_log_launch_plan_logs_notes(caplog):
    logger = logging.getLogger("test.launch")
    plan = LaunchPlan(
        command=["aether"],
        env={},
        transport="h3",
        mtu=1280,
        nat64=None,
        notes=["a note"],
    )
    with caplog.at_level(logging.INFO, logger="test.launch"):
        log_launch_plan(logger, plan)
    assert any("Launch plan" in record.message for record in caplog.records)
    assert any("a note" in record.message for record in caplog.records)


def test_probe_binary_capabilities_parses_help(tmp_path, monkeypatch):
    binary = tmp_path / "aether"
    binary.write_bytes(b"fake-binary")

    class _Result:
        def __init__(self, text: str) -> None:
            self.stdout = text
            self.stderr = ""

    clear_capabilities_cache()
    monkeypatch.setattr(
        transport.subprocess,
        "run",
        lambda *args, **kwargs: _Result("Usage: aether [--inner-mtu N] [--nat64 CC]"),
    )
    caps = probe_binary_capabilities(binary)
    assert caps == BinaryCapabilities(supports_inner_mtu=True, supports_nat64=True, probed=True)

    # Cached by path/size/mtime: the second call does not run the binary again.
    def _fail(*args, **kwargs):
        raise AssertionError("subprocess.run should not be called again")

    monkeypatch.setattr(transport.subprocess, "run", _fail)
    assert probe_binary_capabilities(binary).supports_inner_mtu is True


def test_probe_binary_capabilities_old_binary(tmp_path, monkeypatch):
    binary = tmp_path / "aether-old"
    binary.write_bytes(b"fake-binary")

    class _Result:
        stdout = "Usage: aether [--masque] [--gool] [--nat64 CC] [--bind ADDR]"
        stderr = ""

    clear_capabilities_cache()
    monkeypatch.setattr(transport.subprocess, "run", lambda *args, **kwargs: _Result())
    caps = probe_binary_capabilities(binary)
    assert caps.supports_inner_mtu is False
    assert caps.supports_nat64 is True
    assert caps.probed is True


def test_probe_binary_capabilities_missing_binary(tmp_path):
    clear_capabilities_cache()
    caps = probe_binary_capabilities(tmp_path / "missing")
    assert caps.probed is False
    assert caps.supports_inner_mtu is False
    assert caps.supports_nat64 is False


def test_probe_binary_capabilities_survives_launch_failure(tmp_path, monkeypatch):
    binary = tmp_path / "aether-broken"
    binary.write_bytes(b"not executable")

    def _boom(*args, **kwargs):
        raise OSError("cannot execute")

    clear_capabilities_cache()
    monkeypatch.setattr(transport.subprocess, "run", _boom)
    caps = probe_binary_capabilities(binary)
    assert caps.probed is False
    assert caps.supports_nat64 is True  # optimistic when the probe could not run
