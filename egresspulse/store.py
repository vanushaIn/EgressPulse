"""Thread-safe profile store and probe-result history for the control plane."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from .profiles import (
    DEFAULT_PROFILE_NAMES,
    PROFILE_PRESETS,
    ProbeProfile,
    ProfileError,
    load_profiles,
)


class ProfileExistsError(ValueError):
    """A profile with this name already exists."""


class ProfileNotFoundError(KeyError):
    """No profile with this name exists."""


def _parse_profiles(raw: Any) -> list[ProbeProfile]:
    if isinstance(raw, dict):
        raw = raw.get("profiles", [])
    if not isinstance(raw, list):
        return []
    profiles: list[ProbeProfile] = []
    for item in raw:
        try:
            profiles.append(ProbeProfile.from_dict(item))
        except (ProfileError, TypeError, ValueError):
            continue
    return profiles


class ProfileStore:
    """Persists probe profiles to JSON and keeps recent results in memory."""

    def __init__(
        self,
        path: Path,
        *,
        seed_path: Path | None = None,
        history_limit: int = 500,
    ) -> None:
        self.path = Path(path)
        self.seed_path = Path(seed_path) if seed_path else None
        self._lock = threading.RLock()
        self._profiles: dict[str, ProbeProfile] = {}
        self._history: deque[dict[str, Any]] = deque(maxlen=max(1, int(history_limit)))
        self._latest: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._load()

    # -- persistence ---------------------------------------------------------

    def _load(self) -> None:
        with self._lock:
            if self.path.is_file():
                try:
                    raw = json.loads(self.path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    raw = None
                profiles = _parse_profiles(raw)
                if profiles:
                    self._profiles = {profile.name: profile for profile in profiles}
                    return
            self._profiles = {profile.name: profile for profile in self._seed_profiles()}
            self._save_locked()

    def _seed_profiles(self) -> list[ProbeProfile]:
        if self.seed_path is not None:
            try:
                profiles = load_profiles(self.seed_path)
            except (OSError, ValueError, ProfileError):
                profiles = []
            if profiles:
                return profiles
        return [PROFILE_PRESETS[name] for name in DEFAULT_PROFILE_NAMES if name in PROFILE_PRESETS]

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"profiles": [profile.to_dict() for profile in self._profiles.values()]}
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        fd, temp_name = tempfile.mkstemp(
            prefix=".profiles-", suffix=".json", dir=str(self.path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
            os.replace(temp_name, self.path)
        except BaseException:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise

    # -- profile CRUD --------------------------------------------------------

    def list_profiles(self) -> list[ProbeProfile]:
        with self._lock:
            return list(self._profiles.values())

    def get_profile(self, name: str) -> ProbeProfile:
        with self._lock:
            try:
                return self._profiles[name]
            except KeyError as exc:
                raise ProfileNotFoundError(name) from exc

    def create_profile(self, profile: ProbeProfile) -> ProbeProfile:
        with self._lock:
            if profile.name in self._profiles:
                raise ProfileExistsError(profile.name)
            self._profiles[profile.name] = profile
            self._save_locked()
            return profile

    def update_profile(self, name: str, profile: ProbeProfile) -> ProbeProfile:
        with self._lock:
            if name not in self._profiles:
                raise ProfileNotFoundError(name)
            if profile.name != name and profile.name in self._profiles:
                raise ProfileExistsError(profile.name)
            if profile.name != name:
                del self._profiles[name]
            self._profiles[profile.name] = profile
            self._save_locked()
            return profile

    def delete_profile(self, name: str) -> None:
        with self._lock:
            if name not in self._profiles:
                raise ProfileNotFoundError(name)
            del self._profiles[name]
            self._save_locked()

    # -- results -------------------------------------------------------------

    def add_result(self, result: dict[str, Any]) -> dict[str, Any]:
        record = dict(result)
        record.setdefault("received_at", time.time())
        key = (
            str(record.get("profile", "")),
            str(record.get("target", "")),
            str(record.get("transport", "")),
        )
        with self._lock:
            self._history.append(record)
            self._latest[key] = record
        return record

    def list_results(self, limit: int = 50) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), self._history.maxlen or 500))
        with self._lock:
            items = list(self._history)
        return list(reversed(items[-limit:]))

    def latest_results(self) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._latest.values())
        return sorted(
            items,
            key=lambda item: (
                str(item.get("profile", "")),
                str(item.get("target", "")),
                str(item.get("transport", "")),
            ),
        )

    def result_count(self) -> int:
        with self._lock:
            return len(self._history)
