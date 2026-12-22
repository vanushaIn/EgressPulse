"""Configuration parsing, validation and environment overrides."""

from __future__ import annotations

import json

import pytest

from egresspulse.config import (
    AgentConfig,
    ApiConfig,
    ConfigError,
    load_agent_config_file,
    parse_host_port,
)
from egresspulse.constants import (
    DEFAULT_BIND_HOST,
    DEFAULT_BIND_PORT,
    DEFAULT_INTERVAL,
    DEFAULT_METRICS_PORT,
)
from egresspulse.profiles import DEFAULT_PROFILE_NAMES


@pytest.mark.parametrize(
    "value, expected",
    [
        ("127.0.0.1:1819", ("127.0.0.1", 1819)),
        ("0.0.0.0:1819", ("0.0.0.0", 1819)),
        ("[::1]:1819", ("::1", 1819)),
        ("1900", (DEFAULT_BIND_HOST, 1900)),
        ("", (DEFAULT_BIND_HOST, DEFAULT_BIND_PORT)),
    ],
)
def test_parse_host_port_valid(value, expected):
    assert parse_host_port(value, default_host=DEFAULT_BIND_HOST, default_port=DEFAULT_BIND_PORT) == expected


@pytest.mark.parametrize("value", ["host", "host:notaport", "host:0", "host:70000", "[::1]", "::1:1819"])
def test_parse_host_port_invalid(value):
    with pytest.raises(ConfigError):
        parse_host_port(value, default_host=DEFAULT_BIND_HOST, default_port=DEFAULT_BIND_PORT)


def test_agent_config_defaults():
    config = AgentConfig()
    assert config.profiles == DEFAULT_PROFILE_NAMES
    assert config.metrics_port == DEFAULT_METRICS_PORT
    assert config.interval == DEFAULT_INTERVAL
    assert config.transport == "auto"
    assert config.nat64 == "GB"
    assert config.inner_mtu == 1280
    assert config.direct is False
    assert config.lab_bridge is False
    assert config.port_for(0) == DEFAULT_BIND_PORT
    assert config.port_for(2) == DEFAULT_BIND_PORT + 2


def test_agent_config_expose_socks_updates_bind_endpoint():
    config = AgentConfig(expose_socks="127.0.0.1:1900")
    assert (config.bind_host, config.bind_port) == ("127.0.0.1", 1900)
    assert config.port_for(1) == 1901


@pytest.mark.parametrize(
    "kwargs",
    [
        {"inner_mtu": 1199},
        {"inner_mtu": 1381},
        {"nat64": "DE"},
        {"transport": "h4"},
        {"scan_mode": "ludicrous-speed"},
        {"ip_version": "v5"},
        {"metrics_port": -1},
        {"metrics_port": 70000},
        {"interval": 1.0},
        {"timeout": 0.5},
        {"fallback_timeout": 0.1},
        {"download_bytes": -1},
        {"bind_port": 0},
        {"expose_socks": "bad"},
    ],
)
def test_agent_config_validation(kwargs):
    with pytest.raises(ConfigError):
        AgentConfig(**kwargs)


def test_agent_config_metrics_port_zero_is_allowed():
    assert AgentConfig(metrics_port=0).metrics_port == 0


def test_agent_config_from_env():
    env = {
        "EGRESSPULSE_PROFILES": "http2-probe, nat64-transition",
        "EGRESSPULSE_TARGETS": "http://127.0.0.1:8080/trace,http://127.0.0.1:8080/trace2",
        "EGRESSPULSE_SPEED_TARGET": "none",
        "EGRESSPULSE_METRICS_PORT": "9200",
        "EGRESSPULSE_INTERVAL": "30",
        "EGRESSPULSE_AETHER": "/opt/egresspulse/aether",
        "EGRESSPULSE_TRANSPORT": "h2",
        "EGRESSPULSE_NAT64": "nl",
        "EGRESSPULSE_INNER_MTU": "1300",
        "EGRESSPULSE_LAB_BRIDGE": "true",
        "EGRESSPULSE_DIRECT": "1",
        "EGRESSPULSE_API_URL": "http://api:8080",
        "EGRESSPULSE_EXPECTED_REGION": "gb",
        "EGRESSPULSE_LOG_FORMAT": "json",
    }
    config = AgentConfig.from_env(env)
    assert config.profiles == ("http2-probe", "nat64-transition")
    assert config.targets == ("http://127.0.0.1:8080/trace", "http://127.0.0.1:8080/trace2")
    assert config.speed_target == ""  # "none" disables throughput probes
    assert config.metrics_port == 9200
    assert config.interval == 30.0
    assert config.aether_path == "/opt/egresspulse/aether"
    assert config.transport == "h2"
    assert config.nat64 == "NL"
    assert config.inner_mtu == 1300
    assert config.lab_bridge is True
    assert config.direct is True
    assert config.api_url == "http://api:8080"
    assert config.expected_region == "GB"


def test_agent_config_from_env_defaults():
    config = AgentConfig.from_env({})
    assert config.profiles == DEFAULT_PROFILE_NAMES
    assert config.targets == ()
    assert config.metrics_port == DEFAULT_METRICS_PORT
    assert config.lab_bridge is False
    assert config.direct is False


def test_agent_config_roundtrip():
    config = AgentConfig(
        profiles=("http3-probe",),
        targets=("http://127.0.0.1:1/trace",),
        speed_target=None,
        metrics_port=0,
        lab_bridge=True,
        expose_socks="127.0.0.1:1900",
        expected_region="gb",
    )
    data = config.to_dict()
    assert AgentConfig.from_dict(json.loads(json.dumps(data))) == config


def test_api_config_from_env_and_store_path(tmp_path):
    path = tmp_path / "profiles.json"
    config = ApiConfig.from_env(
        {
            "EGRESSPULSE_API_HOST": "127.0.0.1",
            "EGRESSPULSE_API_PORT": "8081",
            "EGRESSPULSE_PROFILES_PATH": str(path),
            "EGRESSPULSE_PROFILES_SEED": str(tmp_path / "seed.json"),
            "EGRESSPULSE_LOG_LEVEL": "debug",
        }
    )
    assert config.host == "127.0.0.1"
    assert config.port == 8081
    assert config.store_path == path
    assert config.seed_path.endswith("seed.json")
    assert config.log_level == "debug"
    with pytest.raises(ConfigError):
        ApiConfig(port=0)


def test_load_agent_config_file(tmp_path):
    path = tmp_path / "agent.json"
    path.write_text(json.dumps({"interval": 30}), encoding="utf-8")
    assert load_agent_config_file(path) == {"interval": 30}
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps([1, 2]), encoding="utf-8")
    with pytest.raises(ConfigError):
        load_agent_config_file(bad)
