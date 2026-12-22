# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for the standalone EgressPulse Agent.
#
# Build (from the repository root):
#   pyinstaller --noconfirm packaging/egresspulse-agent.spec
#
# Output:
#   dist/EgressPulseAgent.exe   (Windows)
#   dist/EgressPulseAgent       (Linux / macOS)
#
# The bundled agent exposes the same CLI as ``egresspulse-agent`` and reports
# ``EgressPulse Agent 1.0.0`` via ``EgressPulseAgent --version``. The upstream
# transport engine binary is not bundled; pass --aether <path> or rely on the
# documented direct baseline mode.

from pathlib import Path

ROOT = Path(SPECPATH).parent  # noqa: F821 - SPECPATH is provided by PyInstaller

a = Analysis(
    [str(ROOT / "packaging" / "agent_entry.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "fastapi",
        "uvicorn",
        "pydantic",
        "pytest",
        "mypy",
        "ruff",
        "tkinter",
    ],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="EgressPulseAgent",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
