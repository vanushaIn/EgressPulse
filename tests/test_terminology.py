"""Terminology guard: the repository must not contain legacy product terms."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_guard() -> ModuleType:
    path = REPO_ROOT / "scripts" / "check_terminology.py"
    spec = importlib.util.spec_from_file_location("check_terminology", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = _load_guard()


def test_repository_is_free_of_legacy_terminology() -> None:
    findings = guard.scan_repository(REPO_ROOT)
    assert findings == [], "\n".join(findings[:40])


def test_guard_detects_every_forbidden_fragment_case_insensitively() -> None:
    for term in guard.FORBIDDEN_CASE_INSENSITIVE:
        for variant in (term.lower(), term.upper(), term.title()):
            hits = guard.scan_text(f"before {variant} after")
            assert hits, f"guard missed {variant!r}"
            assert hits[0][0] == 1
            assert hits[0][1] == term


def test_guard_detects_case_sensitive_fragment() -> None:
    for term in guard.FORBIDDEN_CASE_SENSITIVE:
        assert guard.scan_text(f"value {term} done"), f"guard missed {term!r}"
        assert not guard.scan_text(term.upper())


def test_guard_accepts_neutral_text() -> None:
    text = "EgressPulse uses an upstream transport, avoids legacy wording and reports metrics.\n"
    assert guard.scan_text(text) == []


def test_guard_assembles_fragments_at_runtime() -> None:
    source = (REPO_ROOT / "scripts" / "check_terminology.py").read_text(encoding="utf-8")
    for term in guard.FORBIDDEN_CASE_INSENSITIVE:
        assert term not in source
    for term in guard.FORBIDDEN_CASE_SENSITIVE:
        assert term not in source


def test_guard_main_reports_clean_repository(capsys: object) -> None:
    assert guard.main([str(REPO_ROOT)]) == 0
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert "clean" in captured.out


def test_guard_main_fails_on_dirty_directory(tmp_path: Path, capsys: object) -> None:
    term = guard.FORBIDDEN_CASE_INSENSITIVE[0]
    (tmp_path / "note.txt").write_text(f"legacy {term.lower()} mention\n", encoding="utf-8")
    assert guard.main([str(tmp_path)]) == 1
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert "note.txt" in captured.err
    assert "forbidden term" in captured.err


def test_guard_skips_binary_files(tmp_path: Path) -> None:
    term = guard.FORBIDDEN_CASE_INSENSITIVE[0]
    payload = b"\x00\x01" + term.lower().encode("ascii") + b"\x00" * 16
    (tmp_path / "blob.dat").write_bytes(payload)
    assert guard.scan_repository(tmp_path) == []
