"""Check the files the PyPI workflow is about to upload.

    python packaging/check_dist.py dist 0.1.0

Exactly one source archive and one wheel, both for this version, holding only
what Kesa's package is made of: nothing from a local folder (settings, keys,
results, notes) can reach PyPI, even if it was lying in the checkout. A
version on PyPI can never be replaced, so this runs before the upload.
"""

from __future__ import annotations

import sys
import tarfile
import zipfile
from pathlib import Path

# Top-level entries allowed inside the source archive (below kesa-<version>/).
SDIST_ALLOWED = {"LICENSE", "PKG-INFO", "README.md", "pyproject.toml", "setup.cfg",
                 "kesa", "kesa.egg-info", "tests"}
# Never in either file, wherever it sits.
FORBIDDEN_SUFFIXES = (".enc", ".key", ".csv", ".log", ".html", ".env", ".tmp")
FORBIDDEN_NAMES = {"CLAUDE.md", "kesa.toml", "config.toml", "settings.local.json"}
FORBIDDEN_DIRS = {"notes", "dogfood", "runs", "drafts", ".claude", ".github",
                  "packaging", "docs", "examples"}
WHEEL_REQUIRED = {"kesa/__init__.py", "kesa/cli.py", "kesa/static/fonts/OFL.txt",
                  "kesa/static/kesa.ico", "kesa/static/kesa.png"}


def _bad_name(path: str) -> str | None:
    parts = path.split("/")
    name = parts[-1]
    if path.startswith("/") or "\\" in path or ".." in parts:
        return "a path that leaves the package"
    if name in FORBIDDEN_NAMES:
        return "a local-only file"
    if name.lower().endswith(FORBIDDEN_SUFFIXES):
        return "a file type that never ships"
    if FORBIDDEN_DIRS & set(parts[:-1]):
        return "a folder that never ships"
    return None


def _has_version(metadata: bytes, version: str) -> bool:
    """The metadata names package kesa at exactly this version."""
    lines = metadata.decode("utf-8", "replace").splitlines()
    return "Name: kesa" in lines and f"Version: {version}" in lines


def check(dist: Path, version: str) -> list[str]:
    """Every problem found, as text; empty when the files are fine."""
    problems: list[str] = []
    files = sorted(p.name for p in dist.iterdir() if p.is_file())
    sdist, wheel = f"kesa-{version}.tar.gz", f"kesa-{version}-py3-none-any.whl"
    if files != sorted([sdist, wheel]):
        return [f"expected exactly {sdist} and {wheel}, found: {', '.join(files) or 'nothing'}"]

    with tarfile.open(dist / sdist) as tar:
        members = tar.getmembers()
        names = [m.name for m in members]
        for dup in sorted({n for n in names if names.count(n) > 1}):
            problems.append(f"{sdist}: {dup} is in it more than once")
        pkg_info = f"kesa-{version}/PKG-INFO"
        if pkg_info not in names:
            problems.append(f"{sdist}: PKG-INFO is missing")
        elif not _has_version(tar.extractfile(pkg_info).read(), version):
            problems.append(f"{sdist}: PKG-INFO is not for version {version}")
        for m in members:
            if not (m.isfile() or m.isdir()):
                problems.append(f"{sdist}: {m.name} is not a plain file or folder")
                continue
            top, _, rest = m.name.partition("/")
            if top != f"kesa-{version}":
                problems.append(f"{sdist}: {m.name} is outside kesa-{version}/")
                continue
            if rest and rest.split("/")[0] not in SDIST_ALLOWED:
                problems.append(f"{sdist}: {rest} is not part of the package")
            why = _bad_name(rest)
            if rest and why:
                problems.append(f"{sdist}: {rest} is {why}")

    with zipfile.ZipFile(dist / wheel) as whl:
        names = whl.namelist()
        info = f"kesa-{version}.dist-info/"
        for dup in sorted({n for n in names if names.count(n) > 1}):
            problems.append(f"{wheel}: {dup} is in it more than once")
        if info + "METADATA" not in names:
            problems.append(f"{wheel}: METADATA is missing")
        elif not _has_version(whl.read(info + "METADATA"), version):
            problems.append(f"{wheel}: METADATA is not for version {version}")
        for n in names:
            if not (n.startswith("kesa/") or n.startswith(info)):
                problems.append(f"{wheel}: {n} is not part of the package")
            why = _bad_name(n)
            if why:
                problems.append(f"{wheel}: {n} is {why}")
        for need in sorted(WHEEL_REQUIRED - set(names)):
            problems.append(f"{wheel}: {need} is missing")
        entry = info + "entry_points.txt"
        if entry not in names or "kesa = kesa.cli:main" not in whl.read(entry).decode():
            problems.append(f"{wheel}: the kesa command (kesa.cli:main) is missing")
    return problems


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__.strip().splitlines()[0])
        print("usage: python packaging/check_dist.py DIST_FOLDER VERSION")
        return 2
    problems = check(Path(argv[0]), argv[1])
    for p in problems:
        print(f"::error::{p}")
    if not problems:
        print(f"OK: kesa {argv[1]}, one source archive and one wheel, nothing extra.")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
