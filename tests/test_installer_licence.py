"""The installer's licence page: a plain risk notice, then the MIT licence unchanged.

LICENSE stays pure MIT (so GitHub recognises it); the installer shows its own file.
Offline.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NOTICE = ROOT / "packaging" / "installer-licence.txt"


def test_installer_licence_is_the_notice_then_mit_word_for_word():
    text = NOTICE.read_text(encoding="ascii")            # plain ASCII: Inno reads .txt as ANSI
    notice, _, mit = text.partition("\nMIT License\n")
    assert "early experimental software that moves real money" in notice
    assert "can't be reversed" in notice and "at your own risk" in notice
    licence = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert ("MIT License\n" + mit).strip() == licence.strip()


def test_installer_points_at_it():
    iss = (ROOT / "packaging" / "kesa.iss").read_text(encoding="utf-8")
    assert "LicenseFile=installer-licence.txt" in iss
    assert "LicenseFile=..\\LICENSE" not in iss
