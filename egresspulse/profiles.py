"""Probe profile definitions and (de)serialisation.

A profile is a declarative description of one synthetic probe path:

* which transport flags the upstream engine receives;
* which inner MTU and NAT64 region are used;
* which targets are checked;
* whether an H3 attempt may fall back to H2.

The three shipped profiles map to the acceptance criteria of the product:
``http2-probe``, ``http3-probe`` and ``nat64-transition``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .constants import (
    DEFAULT_DOWNLOAD_BYTES,
    DEFAULT_INTERVAL,
    DEFAULT_SPEED_TARGET,
    DEFAULT_TARGET,
    DEFAULT_UPLOAD_BYTES,
    INNER_MTU_DEFAULT,
    INNER_MTU_MAX,
    INNER_MTU_MIN,
    NAT64_CHOICES,
    NAT64_DEFAULT,
)

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,40}$")
_URL_RE = re.compile(r"^https?://[^\s/]+", re.IGNORECASE)


class ProfileError(ValueError):
    """A probe profile is malformed or cannot be serialised."""


@dataclass(frozen=True)
class ProbeProfile:
    """One declarative probe path."""

    name: str
    description: str = ""
    aether_args: tuple[str, ...] = ("--masque",)
    transport: str = "h3"  # h3 | h2
    fallback: str | None = "h2"
    inner_mtu: int = INNER_MTU_DEFAULT
    nat64: str | None = None
    targets: tuple[str, ...] = (DEFAULT_TARGET,)
    speed_target: str | None = DEFAULT_SPEED_TARGET
    download_bytes: int = DEFAULT_DOWNLOAD_BYTES
    upload_bytes: int = DEFAULT_UPLOAD_BYTES
    interval_seconds: float = DEFAULT_INTERVAL
    expected_region: str | None = None

    def __post_init__(self) -> None:
        if not _NAME_RE.match(self.name):
            raise ProfileError(
                "profile name must match ^[a-z0-9][a-z0-9-]{1,40}$"
            )
        if self.transport not in ("h3", "h2"):
            raise ProfileError("transport must be 'h3' or 'h2'")
        if self.fallback not in (None, "h2"):
            raise ProfileError("fallback must be None or 'h2'")
        if self.fallback == self.transport:
            raise ProfileError("fallback must differ from transport")
        if not INNER_MTU_MIN <= int(self.inner_mtu) <= INNER_MTU_MAX:
            raise ProfileError(
                f"inner_mtu must be {INNER_MTU_MIN}..{INNER_MTU_MAX}"
            )
        if self.nat64 is not None:
            nat64 = str(self.nat64).strip().upper()
            if nat64 not in NAT64_CHOICES:
                raise ProfileError(
                    f"nat64 must be one of {', '.join(NAT64_CHOICES)}"
                )
            object.__setattr__(self, "nat64", nat64)
        if not self.targets:
            raise ProfileError("at least one target URL is required")
        for target in self.targets:
            if not _URL_RE.match(target):
                raise ProfileError(f"target must be an http(s) URL: {target!r}")
        if self.speed_target is not None and not _URL_RE.match(self.speed_target):
            raise ProfileError("speed_target must be an http(s) URL")
        if int(self.download_bytes) < 0 or int(self.upload_bytes) < 0:
            raise ProfileError("download_bytes/upload_bytes must be >= 0")
        if float(self.interval_seconds) < 5.0:
            raise ProfileError("interval_seconds must be >= 5")
        if self.expected_region is not None:
            region = str(self.expected_region).strip().upper()
            if len(region) != 2 or not region.isalpha():
                raise ProfileError("expected_region must be a two-letter code")
            object.__setattr__(self, "expected_region", region)

    def with_overrides(self, **kwargs: Any) -> ProbeProfile:
        return replace(self, **kwargs)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "aether_args": list(self.aether_args),
            "transport": self.transport,
            "fallback": self.fallback,
            "inner_mtu": int(self.inner_mtu),
            "nat64": self.nat64,
            "targets": list(self.targets),
            "speed_target": self.speed_target,
            "download_bytes": int(self.download_bytes),
            "upload_bytes": int(self.upload_bytes),
            "interval_seconds": float(self.interval_seconds),
            "expected_region": self.expected_region,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProbeProfile:
        if not isinstance(data, dict):
            raise ProfileError("profile must be a JSON object")
        try:
            name = str(data["name"])
        except KeyError as exc:
            raise ProfileError("profile.name is required") from exc
        args = data.get("aether_args", ["--masque"])
        if not isinstance(args, (list, tuple)) or not all(
            isinstance(item, str) for item in args
        ):
            raise ProfileError("aether_args must be a list of strings")
        targets = data.get("targets", [DEFAULT_TARGET])
        if not isinstance(targets, (list, tuple)) or not all(
            isinstance(item, str) for item in targets
        ):
            raise ProfileError("targets must be a list of URLs")
        return cls(
            name=name,
            description=str(data.get("description", "")),
            aether_args=tuple(args),
            transport=str(data.get("transport", "h3")).lower(),
            fallback=(
                None
                if data.get("fallback") in (None, "", "none", False)
                else str(data.get("fallback")).lower()
            ),
            inner_mtu=int(data.get("inner_mtu", INNER_MTU_DEFAULT)),
            nat64=(
                None
                if data.get("nat64") in (None, "")
                else str(data.get("nat64")).upper()
            ),
            targets=tuple(targets),
            speed_target=(
                None
                if data.get("speed_target") in (None, "", "none", False)
                else str(data.get("speed_target"))
            ),
            download_bytes=int(data.get("download_bytes", DEFAULT_DOWNLOAD_BYTES)),
            upload_bytes=int(data.get("upload_bytes", DEFAULT_UPLOAD_BYTES)),
            interval_seconds=float(data.get("interval_seconds", DEFAULT_INTERVAL)),
            expected_region=(
                None
                if data.get("expected_region") in (None, "")
                else str(data.get("expected_region")).upper()
            ),
        )


def _preset(
    name: str,
    description: str,
    *args: str,
    transport: str,
    fallback: str | None,
    nat64: str | None = None,
    inner_mtu: int = INNER_MTU_DEFAULT,
) -> ProbeProfile:
    return ProbeProfile(
        name=name,
        description=description,
        aether_args=tuple(args),
        transport=transport,
        fallback=fallback,
        nat64=nat64,
        inner_mtu=inner_mtu,
    )


PROFILE_PRESETS: dict[str, ProbeProfile] = {
    "http2-probe": _preset(
        "http2-probe",
        "HTTP/2 transport path with a 1280-byte inner MTU",
        "--masque",
        "--h2",
        transport="h2",
        fallback=None,
    ),
    "http3-probe": _preset(
        "http3-probe",
        "HTTP/3 transport path with automatic HTTP/2 fallback",
        "--masque",
        transport="h3",
        fallback="h2",
    ),
    "nat64-transition": _preset(
        "nat64-transition",
        "Chained NAT64 transition profile (HTTP/3, 1280-byte MTU, GB)",
        "--gool",
        transport="h3",
        fallback="h2",
        nat64=NAT64_DEFAULT,
    ),
}

DEFAULT_PROFILE_NAMES: tuple[str, ...] = tuple(PROFILE_PRESETS)


def resolve_profiles(
    names: Iterable[str] | None = None,
    *,
    custom: Iterable[ProbeProfile] | None = None,
) -> list[ProbeProfile]:
    """Return selected profiles from presets plus optional custom entries."""
    available: dict[str, ProbeProfile] = dict(PROFILE_PRESETS)
    for profile in custom or ():
        available[profile.name] = profile
    if names is None:
        selected = list(DEFAULT_PROFILE_NAMES)
    else:
        selected = [str(name) for name in names]
    unknown = [name for name in selected if name not in available]
    if unknown:
        raise ProfileError(f"unknown profile(s): {', '.join(unknown)}")
    return [available[name] for name in selected]


def load_profiles(path: Path) -> list[ProbeProfile]:
    """Load a JSON array (or an object with a ``profiles`` array)."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = data.get("profiles", [])
    if not isinstance(data, list):
        raise ProfileError("profiles file must contain a JSON array")
    return [ProbeProfile.from_dict(item) for item in data]


def dump_profiles(profiles: Iterable[ProbeProfile]) -> str:
    return json.dumps(
        [profile.to_dict() for profile in profiles],
        ensure_ascii=False,
        indent=2,
    )
