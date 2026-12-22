"""Probe profile contract: presets, validation and (de)serialisation."""

from __future__ import annotations

import json

import pytest

from egresspulse.constants import DEFAULT_SPEED_TARGET, DEFAULT_TARGET
from egresspulse.profiles import (
    DEFAULT_PROFILE_NAMES,
    PROFILE_PRESETS,
    ProbeProfile,
    ProfileError,
    dump_profiles,
    load_profiles,
    resolve_profiles,
)


def test_shipped_profile_names():
    assert DEFAULT_PROFILE_NAMES == ("http2-probe", "http3-probe", "nat64-transition")
    assert tuple(PROFILE_PRESETS) == DEFAULT_PROFILE_NAMES


def test_http2_probe_preset():
    profile = PROFILE_PRESETS["http2-probe"]
    assert profile.aether_args == ("--masque", "--h2")
    assert profile.transport == "h2"
    assert profile.fallback is None
    assert profile.inner_mtu == 1280
    assert profile.nat64 is None
    assert profile.targets == (DEFAULT_TARGET,)
    assert profile.speed_target == DEFAULT_SPEED_TARGET


def test_http3_probe_preset_falls_back_to_h2():
    profile = PROFILE_PRESETS["http3-probe"]
    assert profile.transport == "h3"
    assert profile.fallback == "h2"
    assert "--h2" not in profile.aether_args
    assert profile.inner_mtu == 1280
    assert profile.nat64 is None


def test_nat64_transition_preset():
    profile = PROFILE_PRESETS["nat64-transition"]
    assert profile.aether_args == ("--gool",)
    assert profile.nat64 == "GB"
    assert profile.inner_mtu == 1280
    assert profile.transport == "h3"
    assert profile.fallback == "h2"


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"name": "X"}, "profile name"),
        ({"name": "a"}, "profile name"),
        ({"name": "bad_name"}, "profile name"),
        ({"name": "ok-name", "transport": "h4"}, "transport"),
        ({"name": "ok-name", "transport": "h3", "fallback": "h3"}, "fallback"),
        ({"name": "ok-name", "fallback": "h3"}, "fallback"),
        ({"name": "ok-name", "inner_mtu": 1100}, "inner_mtu"),
        ({"name": "ok-name", "inner_mtu": 1400}, "inner_mtu"),
        ({"name": "ok-name", "nat64": "DE"}, "nat64"),
        ({"name": "ok-name", "targets": ()}, "target"),
        ({"name": "ok-name", "targets": ("ftp://example.org",)}, "target"),
        ({"name": "ok-name", "speed_target": "not-a-url"}, "speed_target"),
        ({"name": "ok-name", "download_bytes": -1}, "download_bytes"),
        ({"name": "ok-name", "upload_bytes": -5}, "upload_bytes"),
        ({"name": "ok-name", "interval_seconds": 1.0}, "interval_seconds"),
        ({"name": "ok-name", "expected_region": "GBR"}, "expected_region"),
    ],
)
def test_profile_validation_rejects_bad_values(kwargs, message):
    with pytest.raises(ProfileError, match=message):
        ProbeProfile(**kwargs)


def test_profile_normalises_nat64_and_region():
    profile = ProbeProfile(name="ok-name", nat64=" gb ", expected_region="de")
    assert profile.nat64 == "GB"
    assert profile.expected_region == "DE"


def test_profile_roundtrip():
    for profile in PROFILE_PRESETS.values():
        restored = ProbeProfile.from_dict(profile.to_dict())
        assert restored == profile
        assert json.loads(json.dumps(profile.to_dict())) == profile.to_dict()


def test_from_dict_rejects_non_object_and_missing_name():
    with pytest.raises(ProfileError, match="JSON object"):
        ProbeProfile.from_dict([])  # type: ignore[arg-type]
    with pytest.raises(ProfileError, match="name is required"):
        ProbeProfile.from_dict({"transport": "h3"})
    with pytest.raises(ProfileError, match="aether_args"):
        ProbeProfile.from_dict({"name": "ok-name", "aether_args": "not-a-list"})
    with pytest.raises(ProfileError, match="targets"):
        ProbeProfile.from_dict({"name": "ok-name", "targets": "not-a-list"})


def test_from_dict_accepts_none_strings():
    profile = ProbeProfile.from_dict(
        {
            "name": "custom-probe",
            "transport": "h2",
            "fallback": "none",
            "nat64": "",
            "speed_target": "none",
            "expected_region": "",
        }
    )
    assert profile.fallback is None
    assert profile.nat64 is None
    assert profile.speed_target is None
    assert profile.expected_region is None


def test_with_overrides_validates():
    profile = PROFILE_PRESETS["http3-probe"]
    changed = profile.with_overrides(inner_mtu=1300, targets=("http://127.0.0.1:8080/trace",))
    assert changed.inner_mtu == 1300
    assert changed.targets == ("http://127.0.0.1:8080/trace",)
    assert profile.inner_mtu == 1280  # original untouched
    with pytest.raises(ProfileError):
        profile.with_overrides(inner_mtu=999)


def test_resolve_profiles_defaults_and_selection():
    assert [p.name for p in resolve_profiles()] == list(DEFAULT_PROFILE_NAMES)
    assert [p.name for p in resolve_profiles(["http3-probe"])] == ["http3-probe"]
    with pytest.raises(ProfileError, match="unknown profile"):
        resolve_profiles(["missing"])


def test_resolve_profiles_with_custom_entries():
    custom = ProbeProfile(name="custom-probe", transport="h2", fallback=None)
    resolved = resolve_profiles(["custom-probe", "http3-probe"], custom=[custom])
    assert [p.name for p in resolved] == ["custom-probe", "http3-probe"]


def test_load_and_dump_profiles(tmp_path):
    path = tmp_path / "profiles.json"
    profiles = [PROFILE_PRESETS["http2-probe"], PROFILE_PRESETS["nat64-transition"]]
    path.write_text(dump_profiles(profiles), encoding="utf-8")
    loaded = load_profiles(path)
    assert loaded == profiles

    wrapped = tmp_path / "wrapped.json"
    wrapped.write_text(json.dumps({"profiles": [profiles[0].to_dict()]}), encoding="utf-8")
    assert load_profiles(wrapped) == [profiles[0]]

    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"profiles": "nope"}), encoding="utf-8")
    with pytest.raises(ProfileError):
        load_profiles(bad)
