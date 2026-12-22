"""FastAPI control plane: profile CRUD, result ingestion and persistence."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from egresspulse.api import create_app
from egresspulse.config import ApiConfig
from egresspulse.profiles import PROFILE_PRESETS, dump_profiles
from egresspulse.store import ProfileExistsError, ProfileNotFoundError, ProfileStore


@pytest.fixture()
def profiles_path(tmp_path):
    return tmp_path / "state" / "profiles.json"


@pytest.fixture()
def client(profiles_path):
    app = create_app(ApiConfig(profiles_path=str(profiles_path)))
    with TestClient(app) as test_client:
        yield test_client


def _new_profile(**overrides):
    payload = {
        "name": "lab-probe",
        "description": "Loopback lab profile",
        "aether_args": ["--masque"],
        "transport": "h2",
        "fallback": None,
        "inner_mtu": 1300,
        "nat64": None,
        "targets": ["http://127.0.0.1:8080/trace"],
        "speed_target": None,
        "download_bytes": 0,
        "upload_bytes": 0,
        "interval_seconds": 15,
        "expected_region": None,
    }
    payload.update(overrides)
    return payload


def _result(**overrides):
    payload = {
        "profile": "http3-probe",
        "transport": "h3",
        "target": "https://www.cloudflare.com/cdn-cgi/trace",
        "success": True,
        "rtt_ms": 21.5,
        "tls_ms": 9.0,
        "download_mbps": 24.0,
        "upload_mbps": 4.0,
        "duration_ms": 1800.0,
        "targets": [],
    }
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------------------
# Meta endpoints and seeding
# ---------------------------------------------------------------------------


def test_meta_endpoints(client):
    root = client.get("/")
    assert root.status_code == 200
    body = root.json()
    assert body["service"] == "egresspulse-api"
    assert body["version"] == "1.0.0"
    assert "/api/v1/profiles" in body["endpoints"]
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/readyz").json() == {"status": "ok"}


def test_profiles_are_seeded_from_presets(client, profiles_path):
    response = client.get("/api/v1/profiles")
    assert response.status_code == 200
    items = response.json()
    assert [item["name"] for item in items] == ["http2-probe", "http3-probe", "nat64-transition"]
    by_name = {item["name"]: item for item in items}
    assert by_name["http2-probe"]["aether_args"] == ["--masque", "--h2"]
    assert by_name["http2-probe"]["transport"] == "h2"
    assert by_name["http2-probe"]["fallback"] is None
    assert by_name["nat64-transition"]["nat64"] == "GB"
    assert by_name["nat64-transition"]["aether_args"] == ["--gool"]
    assert by_name["http3-probe"]["transport"] == "h3"
    assert by_name["http3-probe"]["fallback"] == "h2"
    assert profiles_path.is_file()
    stored = json.loads(profiles_path.read_text(encoding="utf-8"))
    assert [item["name"] for item in stored["profiles"]] == [
        "http2-probe",
        "http3-probe",
        "nat64-transition",
    ]


def test_seed_file_overrides_presets(tmp_path):
    seed = tmp_path / "seed.json"
    seed.write_text(dump_profiles([PROFILE_PRESETS["http2-probe"]]), encoding="utf-8")
    app = create_app(
        ApiConfig(profiles_path=str(tmp_path / "profiles.json"), seed_path=str(seed))
    )
    with TestClient(app) as client:
        names = [item["name"] for item in client.get("/api/v1/profiles").json()]
    assert names == ["http2-probe"]


def test_get_single_profile_and_404(client):
    response = client.get("/api/v1/profiles/http3-probe")
    assert response.status_code == 200
    assert response.json()["name"] == "http3-probe"
    missing = client.get("/api/v1/profiles/nope")
    assert missing.status_code == 404
    assert "nope" in missing.json()["detail"]


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------


def test_create_profile(client, profiles_path):
    response = client.post("/api/v1/profiles", json=_new_profile())
    assert response.status_code == 201
    body = response.json()
    assert body["name"] == "lab-probe"
    assert body["inner_mtu"] == 1300
    assert body["fallback"] is None
    assert body["targets"] == ["http://127.0.0.1:8080/trace"]

    fetched = client.get("/api/v1/profiles/lab-probe")
    assert fetched.status_code == 200
    assert fetched.json() == body
    names = [item["name"] for item in client.get("/api/v1/profiles").json()]
    assert names == ["http2-probe", "http3-probe", "nat64-transition", "lab-probe"]
    stored = json.loads(profiles_path.read_text(encoding="utf-8"))
    assert "lab-probe" in [item["name"] for item in stored["profiles"]]


def test_create_profile_accepts_fallback_none_string(client):
    response = client.post(
        "/api/v1/profiles",
        json=_new_profile(name="h3-only", transport="h3", fallback="none"),
    )
    assert response.status_code == 201
    assert response.json()["fallback"] is None
    assert response.json()["transport"] == "h3"


def test_create_duplicate_profile_conflicts(client):
    assert client.post("/api/v1/profiles", json=_new_profile()).status_code == 201
    duplicate = client.post("/api/v1/profiles", json=_new_profile(description="again"))
    assert duplicate.status_code == 409
    assert "already exists" in duplicate.json()["detail"]
    preset_duplicate = client.post(
        "/api/v1/profiles", json=_new_profile(name="http2-probe", transport="h2", fallback=None)
    )
    assert preset_duplicate.status_code == 409


@pytest.mark.parametrize(
    "overrides",
    [
        {"name": "UPPER"},
        {"name": "x"},
        {"name": "bad_name"},
        {"transport": "h4"},
        {"transport": "h3", "fallback": "h3"},
        {"fallback": "h3"},
        {"inner_mtu": 1000},
        {"inner_mtu": 1500},
        {"nat64": "DE"},
        {"targets": []},
        {"targets": ["ftp://example.org/trace"]},
        {"speed_target": "ftp://example.org"},
        {"download_bytes": -1},
        {"upload_bytes": -1},
        {"interval_seconds": 1},
        {"expected_region": "GBR"},
    ],
)
def test_create_profile_validation(client, overrides):
    response = client.post("/api/v1/profiles", json=_new_profile(**overrides))
    assert response.status_code == 422, response.text


def test_update_profile(client):
    assert client.post("/api/v1/profiles", json=_new_profile()).status_code == 201
    updated_payload = _new_profile(
        description="Updated",
        transport="h3",
        fallback="h2",
        inner_mtu=1280,
        targets=["http://127.0.0.1:9090/trace"],
    )
    response = client.put("/api/v1/profiles/lab-probe", json=updated_payload)
    assert response.status_code == 200
    body = response.json()
    assert body["description"] == "Updated"
    assert body["transport"] == "h3"
    assert body["fallback"] == "h2"
    assert body["inner_mtu"] == 1280
    assert body["targets"] == ["http://127.0.0.1:9090/trace"]
    assert client.get("/api/v1/profiles/lab-probe").json() == body


def test_update_profile_rename_and_conflicts(client):
    assert client.post("/api/v1/profiles", json=_new_profile()).status_code == 201
    assert client.post("/api/v1/profiles", json=_new_profile(name="second-probe")).status_code == 201

    conflict = client.put("/api/v1/profiles/lab-probe", json=_new_profile(name="second-probe"))
    assert conflict.status_code == 409

    renamed = client.put("/api/v1/profiles/lab-probe", json=_new_profile(name="renamed-probe"))
    assert renamed.status_code == 200
    assert client.get("/api/v1/profiles/lab-probe").status_code == 404
    assert client.get("/api/v1/profiles/renamed-probe").status_code == 200

    missing = client.put("/api/v1/profiles/nope", json=_new_profile(name="nope"))
    assert missing.status_code == 404

    invalid = client.put("/api/v1/profiles/renamed-probe", json=_new_profile(name="renamed-probe", inner_mtu=10))
    assert invalid.status_code == 422


def test_delete_profile(client):
    assert client.post("/api/v1/profiles", json=_new_profile()).status_code == 201
    response = client.delete("/api/v1/profiles/lab-probe")
    assert response.status_code == 204
    assert response.content == b""
    assert client.get("/api/v1/profiles/lab-probe").status_code == 404
    assert client.delete("/api/v1/profiles/lab-probe").status_code == 404


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


def test_ingest_and_query_results(client):
    first = client.post("/api/v1/results", json=_result())
    assert first.status_code == 202
    body = first.json()
    assert body["accepted"] is True
    assert isinstance(body["received_at"], float)

    second = client.post(
        "/api/v1/results",
        json=_result(profile="http2-probe", transport="h2", success=False, error="timeout"),
    )
    assert second.status_code == 202
    third = client.post(
        "/api/v1/results",
        json=_result(profile="http2-probe", transport="h2", success=True, rtt_ms=11.0),
    )
    assert third.status_code == 202

    history = client.get("/api/v1/results?limit=2").json()
    assert len(history) == 2
    assert history[0]["rtt_ms"] == 11.0  # newest first
    assert history[1]["success"] is False
    assert client.get("/api/v1/results").json().__len__() == 3

    latest = client.get("/api/v1/results/latest").json()
    assert len(latest) == 2
    by_key = {(item["profile"], item["transport"]): item for item in latest}
    assert by_key[("http3-probe", "h3")]["success"] is True
    assert by_key[("http2-probe", "h2")]["rtt_ms"] == 11.0
    assert all("received_at" in item for item in latest)

    status = client.get("/api/v1/status").json()
    assert status["service"] == "egresspulse-api"
    assert status["profiles"] == 3
    assert status["results"] == 3
    assert len(status["latest"]) == 2


def test_result_ingestion_validation(client):
    missing = _result()
    del missing["profile"]
    response = client.post("/api/v1/results", json=missing)
    assert response.status_code == 422
    assert "profile" in response.json()["detail"]

    not_bool = client.post("/api/v1/results", json=_result(success="yes"))
    assert not_bool.status_code == 422
    assert client.get("/api/v1/results").json() == []

    assert client.get("/api/v1/results?limit=0").status_code == 422
    assert client.get("/api/v1/results?limit=10000").status_code == 422


# ---------------------------------------------------------------------------
# Persistence and store behaviour
# ---------------------------------------------------------------------------


def test_profiles_persist_across_app_restarts(profiles_path):
    first_app = create_app(ApiConfig(profiles_path=str(profiles_path)))
    with TestClient(first_app) as first_client:
        assert first_client.post("/api/v1/profiles", json=_new_profile()).status_code == 201
        assert first_client.delete("/api/v1/profiles/http2-probe").status_code == 204

    second_app = create_app(ApiConfig(profiles_path=str(profiles_path)))
    with TestClient(second_app) as second_client:
        names = [item["name"] for item in second_client.get("/api/v1/profiles").json()]
        assert names == ["http3-probe", "nat64-transition", "lab-probe"]


def test_store_recovers_from_corrupt_file(tmp_path):
    path = tmp_path / "profiles.json"
    path.write_text("{not json", encoding="utf-8")
    store = ProfileStore(path)
    assert [profile.name for profile in store.list_profiles()] == [
        "http2-probe",
        "http3-probe",
        "nat64-transition",
    ]
    assert json.loads(path.read_text(encoding="utf-8"))["profiles"]


def test_store_errors_and_history_limit(tmp_path):
    store = ProfileStore(tmp_path / "profiles.json", history_limit=2)
    with pytest.raises(ProfileNotFoundError):
        store.get_profile("missing")
    with pytest.raises(ProfileExistsError):
        store.create_profile(PROFILE_PRESETS["http2-probe"])
    with pytest.raises(ProfileNotFoundError):
        store.update_profile("missing", PROFILE_PRESETS["http2-probe"])
    with pytest.raises(ProfileNotFoundError):
        store.delete_profile("missing")
    for index in range(4):
        store.add_result(_result(rtt_ms=float(index)))
    history = store.list_results(limit=10)
    assert [item["rtt_ms"] for item in history] == [3.0, 2.0]
    assert store.result_count() == 2


def test_store_persists_unicode_and_indentation(tmp_path):
    path = tmp_path / "nested" / "profiles.json"
    store = ProfileStore(path)
    created = store.create_profile(
        PROFILE_PRESETS["http2-probe"].with_overrides(
            name="unicode-probe", description="Лабораторный профиль"
        )
    )
    assert created.description == "Лабораторный профиль"
    text = path.read_text(encoding="utf-8")
    assert "Лабораторный профиль" in text
    assert text.endswith("\n")
    reloaded = ProfileStore(path)
    assert reloaded.get_profile("unicode-probe").description == "Лабораторный профиль"
