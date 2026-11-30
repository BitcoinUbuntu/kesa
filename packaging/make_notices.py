"""Write THIRD-PARTY-NOTICES.txt: the licences of everything the app bundles.

    python packaging/make_notices.py dist/Kesa

packaging/kesa.spec runs this after every build, so the file sits beside
KesaApp.exe (and goes into the installer and the zip). The bundle ships Python
and other people's libraries; their licences (MIT, BSD, Apache, MPL, PSF) let
us do that as long as their notices ship too.

What it covers: Kesa's own licence; Python (whose Windows LICENSE.txt also
carries the notices of the libraries Python bundles, such as OpenSSL and
libffi); every installed distribution that kesa[app] needs, plus any other
distribution PyInstaller copied into the bundle; and the IBM Plex fonts (OFL).
Run it from the environment the app was built in.
"""

from __future__ import annotations

import os
import re
import sys
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT_NAME = "THIRD-PARTY-NOTICES.txt"
_LICENCE_FILE = re.compile(r"(?i)(licen[cs]e|copying|notice|authors)")
_RULE = "=" * 78

_MIT = """MIT License

Copyright (c) {holder}

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE."""


def _name(dist) -> str:
    return dist.metadata["Name"] or "?"


def _key(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _requirement_closure(root: str, extras: set[str]) -> dict[str, metadata.Distribution]:
    """Every installed distribution ``root[extras]`` needs at run time."""
    from packaging.requirements import Requirement   # PyInstaller depends on it

    found: dict[str, metadata.Distribution] = {}
    todo = [(root, set(extras))]
    while todo:
        name, wanted = todo.pop()
        try:
            dist = metadata.distribution(name)
        except metadata.PackageNotFoundError:
            continue
        key = _key(_name(dist))
        if key in found and not wanted:
            continue
        found[key] = dist
        for spec in dist.requires or []:
            req = Requirement(spec)
            if req.marker:
                envs = [{"extra": e} for e in (wanted or {""})]
                if not any(req.marker.evaluate(env) for env in envs):
                    continue
            todo.append((req.name, set(req.extras)))
    return found


def _bundled(bundle: Path) -> dict[str, metadata.Distribution]:
    """Distributions whose top-level packages PyInstaller copied into the bundle."""
    internal = bundle / "_internal"
    if not internal.is_dir():
        return {}
    names = {p.name.split(".")[0] for p in internal.iterdir()}
    owners = metadata.packages_distributions()
    found = {}
    for top in names:
        for dist_name in owners.get(top, []):
            try:
                dist = metadata.distribution(dist_name)
            except metadata.PackageNotFoundError:
                continue
            found[_key(_name(dist))] = dist
    return found


def _licence_texts(dist) -> list[tuple[str, str]]:
    texts = []
    for f in dist.files or []:
        parts = Path(str(f)).parts
        if not any(".dist-info" in p or ".egg-info" in p for p in parts):
            continue
        if not _LICENCE_FILE.search(Path(str(f)).name) and "licenses" not in parts:
            continue
        path = Path(dist.locate_file(f))
        if path.is_file():
            try:
                texts.append((Path(str(f)).name, path.read_text(encoding="utf-8",
                                                                  errors="replace").strip()))
            except OSError:
                pass
    return texts


def _python_licence() -> str:
    for candidate in (Path(sys.base_prefix) / "LICENSE.txt",
                      Path(os.__file__).parent / "LICENSE.txt"):
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8", errors="replace").strip()
    return ("Python is distributed under the Python Software Foundation License: "
            "https://docs.python.org/3/license.html")


def build_notices(bundle: Path | None = None) -> tuple[str, list[str]]:
    """The notices text, and the names of any distributions with no licence text."""
    dists = _requirement_closure("kesa", {"app"})
    if bundle is not None:
        dists.update(_bundled(bundle))
    dists.pop("kesa", None)

    out = [
        "Kesa - third-party notices",
        "",
        "Kesa itself is under the MIT licence (below). The Windows app also includes",
        "Python, the libraries listed here and the IBM Plex fonts, each under its own",
        "licence, reproduced in full.",
        "",
        _RULE, "Kesa", _RULE,
        (ROOT / "LICENSE").read_text(encoding="utf-8").strip(),
        "",
        _RULE, f"Python {sys.version.split()[0]}", _RULE,
        "Python's licence, which also covers the libraries its Windows build includes",
        "(such as bzip2, libffi, Zstandard, OpenSSL - the Apache License 2.0 at its",
        "end - and the Microsoft Visual C++ runtime).",
        "",
        _python_licence(),
        "",
    ]
    missing = []
    for key in sorted(dists):
        dist = dists[key]
        meta = dist.metadata
        header = f"{_name(dist)} {dist.version}"
        licence = meta.get("License-Expression") or meta.get("License") or ""
        if licence and "\n" in licence:     # some put the whole text in the field
            licence = ""
        url = meta.get("Home-page") or next(
            (u.split(",", 1)[1].strip() for u in (meta.get_all("Project-URL") or [])), "")
        out += [_RULE, header, _RULE]
        if licence:
            out.append(f"Licence: {licence}")
        if url:
            out.append(f"Home: {url}")
        texts = _licence_texts(dist)
        if not texts and meta.get("License") and "\n" in meta.get("License"):
            texts = [("License", meta.get("License").strip())]
        if not texts and licence.strip().upper() in ("MIT", "MIT LICENSE") \
                and meta.get("Author"):
            # MIT, but the package ships no licence file: the standard MIT text
            # with its author as the copyright holder.
            texts = [("MIT licence (from the package metadata)",
                      _MIT.format(holder=meta.get("Author")))]
        if not texts:
            missing.append(header)
            out.append("(No licence text was found in the installed package; see its home page.)")
        for fname, text in texts:
            out += ["", f"--- {fname} ---", text]
        out.append("")

    ofl = ROOT / "kesa" / "static" / "fonts" / "OFL.txt"
    out += [_RULE, "IBM Plex fonts", _RULE, ofl.read_text(encoding="utf-8").strip(), ""]
    return "\n".join(out) + "\n", missing


def write_notices(bundle: Path) -> Path:
    text, missing = build_notices(bundle)
    path = Path(bundle) / OUT_NAME
    path.write_text(text, encoding="utf-8")
    print(f"  Wrote {path}")
    for name in missing:
        print(f"  WARNING: no licence text found for {name}")
    return path


if __name__ == "__main__":
    write_notices(Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / "dist" / "Kesa"))
