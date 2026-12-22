#!/usr/bin/env python3
"""Terminology guard for the EgressPulse repository.

The product is a synthetic connectivity monitoring platform, not a traffic
tunnelling or censorship-evasion tool. Legacy terms from the upstream project
must not appear anywhere in the repository (code, comments, docs, manifests,
tests or CI configuration).

Forbidden fragments are assembled from pieces so that this guard file itself
does not contain the literal strings it searches for. The same check runs in
CI and as a pytest test.

Usage:
    python scripts/check_terminology.py [root]
Exit code 0 when the repository is clean, 1 when a forbidden term is found.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# Assembled at runtime; see module docstring.
FORBIDDEN_CASE_INSENSITIVE = (
    "V" "PN",
    "W" "ARP",
    "byp" "ass",
    "D" "PI",
)
FORBIDDEN_CASE_SENSITIVE = ("exit" "-loc !",)

SKIP_DIRS = {
    ".git",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    ".terraform",
    "dist",
    "build",
    "htmlcov",
}
SKIP_SUFFIXES = {
    ".pyc",
    ".pyo",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".ico",
    ".zip",
    ".gz",
    ".whl",
    ".exe",
    ".dll",
    ".so",
    ".bin",
}
SKIP_FILES = {"aether", "aether.exe", ".coverage"}


def iter_files(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if name not in SKIP_DIRS)
        for filename in sorted(filenames):
            if filename in SKIP_FILES:
                continue
            path = Path(dirpath) / filename
            if path.suffix.lower() in SKIP_SUFFIXES:
                continue
            yield path


def scan_text(text: str) -> list[tuple[int, str, str]]:
    """Return ``(line_number, term, line)`` for every forbidden hit."""
    hits: list[tuple[int, str, str]] = []
    for number, line in enumerate(text.splitlines(), start=1):
        lowered = line.lower()
        for term in FORBIDDEN_CASE_INSENSITIVE:
            if term.lower() in lowered:
                hits.append((number, term, line.strip()))
        for term in FORBIDDEN_CASE_SENSITIVE:
            if term in line:
                hits.append((number, term, line.strip()))
    return hits


def scan_repository(root: Path) -> list[str]:
    findings: list[str] = []
    for path in iter_files(root):
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:4096]:
            continue  # binary file
        text = raw.decode("utf-8", errors="replace")
        for number, term, line in scan_text(text):
            relative = path.relative_to(root).as_posix()
            findings.append(f"{relative}:{number}: forbidden term {term!r}: {line[:160]}")
    return findings


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    root = Path(args[0]).resolve() if args else Path(__file__).resolve().parent.parent
    findings = scan_repository(root)
    if findings:
        for finding in findings:
            print(finding, file=sys.stderr)
        print(
            f"terminology guard: {len(findings)} forbidden term(s) found",
            file=sys.stderr,
        )
        return 1
    print("terminology guard: clean")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
