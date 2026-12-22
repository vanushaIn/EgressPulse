"""FastAPI control plane: profile CRUD, result ingestion and status.

Run with ``egresspulse api`` (or ``egresspulse-api``). State is a single JSON
profile store file plus an in-memory result history, and the store is
single-writer: run exactly one replica (the Kubernetes Deployment uses the
Recreate strategy with a ReadWriteOnce volume). See ``docs/RUNBOOK.md`` before
changing the replica count.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field

from .config import ApiConfig
from .constants import (
    API_NAME,
    DEFAULT_DOWNLOAD_BYTES,
    DEFAULT_INTERVAL,
    DEFAULT_SPEED_TARGET,
    DEFAULT_TARGET,
    DEFAULT_UPLOAD_BYTES,
    INNER_MTU_DEFAULT,
    INNER_MTU_MAX,
    INNER_MTU_MIN,
    VERSION,
)
from .profiles import ProbeProfile, ProfileError
from .store import (
    ProfileExistsError,
    ProfileNotFoundError,
    ProfileStore,
)

HTTP_422 = getattr(status, "HTTP_422_UNPROCESSABLE_CONTENT", 422)


class ProfilePayload(BaseModel):
    """Request body for creating or replacing a probe profile."""

    model_config = ConfigDict(extra="ignore")

    name: str = Field(min_length=2, max_length=41, pattern=r"^[a-z0-9][a-z0-9-]{1,40}$")
    description: str = ""
    aether_args: list[str] = Field(default_factory=lambda: ["--masque"])
    transport: str = "h3"
    fallback: str | None = "h2"
    inner_mtu: int = Field(default=INNER_MTU_DEFAULT, ge=INNER_MTU_MIN, le=INNER_MTU_MAX)
    nat64: str | None = None
    targets: list[str] = Field(default_factory=lambda: [DEFAULT_TARGET], min_length=1)
    speed_target: str | None = DEFAULT_SPEED_TARGET
    download_bytes: int = Field(default=DEFAULT_DOWNLOAD_BYTES, ge=0)
    upload_bytes: int = Field(default=DEFAULT_UPLOAD_BYTES, ge=0)
    interval_seconds: float = Field(default=DEFAULT_INTERVAL, ge=5.0)
    expected_region: str | None = None

    def to_profile(self) -> ProbeProfile:
        fallback = self.fallback
        if isinstance(fallback, str):
            fallback = fallback.strip().lower()
            if fallback in ("", "none", "null", "false"):
                fallback = None
        data: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "aether_args": list(self.aether_args),
            "transport": self.transport,
            "fallback": fallback,
            "inner_mtu": self.inner_mtu,
            "nat64": self.nat64,
            "targets": list(self.targets),
            "speed_target": self.speed_target,
            "download_bytes": self.download_bytes,
            "upload_bytes": self.upload_bytes,
            "interval_seconds": self.interval_seconds,
            "expected_region": self.expected_region,
        }
        try:
            return ProbeProfile.from_dict(data)
        except ProfileError as exc:
            raise HTTPException(status_code=HTTP_422, detail=str(exc)) from exc


def _profile_or_404(store: ProfileStore, name: str) -> ProbeProfile:
    try:
        return store.get_profile(name)
    except ProfileNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"profile not found: {name}",
        ) from exc


def create_app(config: ApiConfig | None = None, store: ProfileStore | None = None) -> FastAPI:
    """Build the FastAPI application. ``store`` is injectable for tests."""
    config = config or ApiConfig.from_env()
    if store is None:
        store = ProfileStore(
            config.store_path,
            seed_path=Path(config.seed_path) if config.seed_path else None,
        )

    app = FastAPI(
        title="EgressPulse API",
        version=VERSION,
        description="Control plane for synthetic connectivity and network-resilience probes.",
    )
    app.state.config = config
    app.state.store = store

    @app.get("/", tags=["meta"])
    def root() -> dict[str, Any]:
        return {
            "service": API_NAME,
            "version": VERSION,
            "endpoints": [
                "/healthz",
                "/readyz",
                "/api/v1/profiles",
                "/api/v1/results",
                "/api/v1/status",
            ],
        }

    @app.get("/healthz", tags=["meta"])
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", tags=["meta"])
    def readyz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/v1/profiles", tags=["profiles"])
    def list_profiles() -> list[dict[str, Any]]:
        return [profile.to_dict() for profile in store.list_profiles()]

    @app.post(
        "/api/v1/profiles",
        status_code=status.HTTP_201_CREATED,
        tags=["profiles"],
    )
    def create_profile(payload: ProfilePayload) -> dict[str, Any]:
        profile = payload.to_profile()
        try:
            created = store.create_profile(profile)
        except ProfileExistsError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"profile already exists: {profile.name}",
            ) from exc
        return created.to_dict()

    @app.get("/api/v1/profiles/{name}", tags=["profiles"])
    def get_profile(name: str) -> dict[str, Any]:
        return _profile_or_404(store, name).to_dict()

    @app.put("/api/v1/profiles/{name}", tags=["profiles"])
    def update_profile(name: str, payload: ProfilePayload) -> dict[str, Any]:
        _profile_or_404(store, name)
        profile = payload.to_profile()
        try:
            updated = store.update_profile(name, profile)
        except ProfileExistsError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"profile already exists: {profile.name}",
            ) from exc
        except ProfileNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"profile not found: {name}",
            ) from exc
        return updated.to_dict()

    @app.delete(
        "/api/v1/profiles/{name}",
        status_code=status.HTTP_204_NO_CONTENT,
        tags=["profiles"],
    )
    def delete_profile(name: str) -> Response:
        try:
            store.delete_profile(name)
        except ProfileNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"profile not found: {name}",
            ) from exc
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.post(
        "/api/v1/results",
        status_code=status.HTTP_202_ACCEPTED,
        tags=["results"],
    )
    def ingest_result(payload: dict[str, Any]) -> dict[str, Any]:
        missing = [
            key
            for key in ("profile", "target", "transport", "success", "duration_ms")
            if key not in payload
        ]
        if missing:
            raise HTTPException(
                status_code=HTTP_422,
                detail=f"missing required field(s): {', '.join(missing)}",
            )
        if not isinstance(payload.get("success"), bool):
            raise HTTPException(
                status_code=HTTP_422,
                detail="success must be a boolean",
            )
        record = store.add_result(payload)
        return {"accepted": True, "received_at": record["received_at"]}

    @app.get("/api/v1/results", tags=["results"])
    def list_results(
        limit: int = Query(default=50, ge=1, le=500),
    ) -> list[dict[str, Any]]:
        return store.list_results(limit)

    @app.get("/api/v1/results/latest", tags=["results"])
    def latest_results() -> list[dict[str, Any]]:
        return store.latest_results()

    @app.get("/api/v1/status", tags=["meta"])
    def api_status() -> dict[str, Any]:
        return {
            "service": API_NAME,
            "version": VERSION,
            "profiles": len(store.list_profiles()),
            "results": store.result_count(),
            "latest": store.latest_results(),
        }

    return app


def main(argv: list[str] | None = None) -> int:
    """Console entry point for ``egresspulse-api``."""
    parser = argparse.ArgumentParser(
        prog="egresspulse-api",
        description="EgressPulse control plane (FastAPI + uvicorn)",
    )
    defaults = ApiConfig.from_env()
    parser.add_argument("--host", default=defaults.host)
    parser.add_argument("--port", type=int, default=defaults.port)
    parser.add_argument("--profiles-path", default=defaults.profiles_path)
    parser.add_argument("--seed", default=defaults.seed_path)
    parser.add_argument("--log-level", default=defaults.log_level)
    args = parser.parse_args(argv)
    config = ApiConfig(
        host=args.host,
        port=args.port,
        profiles_path=args.profiles_path,
        seed_path=args.seed,
        log_level=args.log_level,
    )
    import uvicorn

    uvicorn.run(
        create_app(config),
        host=config.host,
        port=config.port,
        log_level=config.log_level,
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
