"""The Windows app's THIRD-PARTY-NOTICES.txt (packaging/make_notices.py)."""

from __future__ import annotations

import runpy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
notices = runpy.run_path(str(ROOT / "packaging" / "make_notices.py"), run_name="notices")


def test_the_notices_carry_kesa_python_the_libraries_and_the_fonts():
    text, missing = notices["build_notices"](None)
    assert text.startswith("Kesa - third-party notices")
    assert "MIT License" in text                       # Kesa's own licence
    assert "PYTHON SOFTWARE FOUNDATION LICENSE" in text.upper()
    for lib in ("httpx", "httpcore", "certifi", "cryptography", "idna"):
        assert f"\n{lib} " in text, lib
    assert "SIL OPEN FONT LICENSE" in text.upper()       # IBM Plex
    core = [m for m in missing if m.split()[0] in ("httpx", "cryptography", "certifi")]
    assert core == []


def test_written_beside_the_programs(tmp_path):
    path = notices["write_notices"](tmp_path)
    assert path == tmp_path / "THIRD-PARTY-NOTICES.txt"
    assert path.read_text(encoding="utf-8").startswith("Kesa - third-party notices")
