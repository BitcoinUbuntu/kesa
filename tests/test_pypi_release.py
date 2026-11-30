"""The PyPI release: the workflow's pins and the check of what it uploads."""

from __future__ import annotations

import importlib.util
import io
import re
import tarfile
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "pypi.yml"

_spec = importlib.util.spec_from_file_location("check_dist", ROOT / "packaging" / "check_dist.py")
check_dist = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_dist)


def _jobs(text: str) -> dict[str, str]:
    """Each job's block of the workflow, by name."""
    body = text.split("\njobs:\n", 1)[1]
    parts = re.split(r"(?m)^  ([a-z]+):\n", body)
    return dict(zip(parts[1::2], parts[2::2]))


def test_every_action_is_pinned_to_a_commit():
    uses = re.findall(r"uses:\s*(\S+)", WORKFLOW.read_text(encoding="utf-8"))
    assert uses
    for u in uses:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", u), u


def test_only_the_publish_job_can_publish_and_only_from_a_tag():
    text = WORKFLOW.read_text(encoding="utf-8")
    top = text.split("\njobs:\n", 1)[0]
    assert "permissions:\n  contents: read" in top
    jobs = _jobs(text)
    assert set(jobs) == {"test", "build", "publish"}
    for name in ("test", "build"):
        assert "id-token" not in jobs[name]
        assert "pypi-publish" not in jobs[name]
    pub = jobs["publish"]
    # a pushed tag only: a run started by hand on a tag must not publish
    assert "if: github.event_name == 'push' && github.ref_type == 'tag'" in pub
    assert "needs: build" in pub
    assert "name: pypi" in pub                  # the environment that waits for approval
    assert "id-token: write" in pub
    assert "contents: write" not in pub
    assert "checkout" not in pub                # it uploads the built files, nothing else


def test_the_publish_job_uploads_only_the_files_the_build_checked():
    jobs = _jobs(WORKFLOW.read_text(encoding="utf-8"))
    build, pub = jobs["build"], jobs["publish"]
    assert "sums: ${{ steps.sums.outputs.sums }}" in build
    assert build.index("check_dist.py") < build.index("sha256sum kesa-*")
    assert "name: pypi-dist" in build and "name: pypi-dist" in pub
    assert "merge-multiple" not in pub          # never every artifact in the run
    assert "${{ needs.build.outputs.sums }}" in pub
    assert "sha256sum -c --strict" in pub
    assert pub.index("sha256sum -c") < pub.index("pypi-publish")


def test_no_checkout_keeps_the_token():
    text = WORKFLOW.read_text(encoding="utf-8")
    assert text.count("actions/checkout@") == text.count("persist-credentials: false") == 2


def test_the_build_uses_only_hash_checked_setuptools():
    build = _jobs(WORKFLOW.read_text(encoding="utf-8"))["build"]
    assert "needs: test" in build
    assert "--require-hashes --no-deps -r packaging/build-setuptools.txt" in build
    assert "pip install -e" not in build and "[dev]" not in build
    assert "packaging/check_dist.py dist" in build
    assert build.index("build_meta") < build.index("check_dist.py")


# --------------------------------------------------------------------------- #
# check_dist                                                                   #
# --------------------------------------------------------------------------- #
V = "0.1.0"


def _meta(version: str = V) -> str:
    return f"Metadata-Version: 2.4\nName: kesa\nVersion: {version}\n"


GOOD_WHEEL = {
    "kesa/__init__.py": "", "kesa/cli.py": "", "kesa/static/fonts/OFL.txt": "",
    "kesa/static/kesa.ico": "", "kesa/static/kesa.png": "",
    f"kesa-{V}.dist-info/METADATA": _meta(),
    f"kesa-{V}.dist-info/entry_points.txt": "[console_scripts]\nkesa = kesa.cli:main\n",
}
GOOD_SDIST = ["PKG-INFO", "pyproject.toml", "README.md", "LICENSE", "kesa/__init__.py",
              "kesa.egg-info/PKG-INFO", "tests/test_x.py"]


def _make(dist: Path, wheel: dict[str, str] | None = None,
          sdist: list[str] | None = None, version: str = V,
          pkg_info: str | None = None) -> Path:
    dist.mkdir(exist_ok=True)
    with zipfile.ZipFile(dist / f"kesa-{version}-py3-none-any.whl", "w") as z:
        for name, body in (GOOD_WHEEL if wheel is None else wheel).items():
            z.writestr(name, body)
    with tarfile.open(dist / f"kesa-{version}.tar.gz", "w:gz") as t:
        for name in (GOOD_SDIST if sdist is None else sdist):
            body = ""
            if name == "PKG-INFO":
                body = pkg_info if pkg_info is not None else _meta(version)
            data = body.encode()
            info = tarfile.TarInfo(f"kesa-{version}/{name}")
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    return dist


def test_a_clean_build_passes(tmp_path):
    assert check_dist.check(_make(tmp_path / "dist"), V) == []
    assert check_dist.main([str(tmp_path / "dist"), V]) == 0


@pytest.mark.parametrize("stray", [
    "CLAUDE.md", "notes/BRIEF.md", "dogfood/NOTES.md", "kesa.toml", "kesa/kesa.key.enc",
    "runs/kesa-run-1.results.csv", "packaging/kesa.spec", "kesa/debug.log",
])
def test_a_stray_local_file_in_the_source_archive_is_refused(tmp_path, stray):
    dist = _make(tmp_path / "dist", sdist=GOOD_SDIST + [stray])
    problems = check_dist.check(dist, V)
    assert problems and any(stray in p for p in problems)
    assert check_dist.main([str(dist), V]) == 1


@pytest.mark.parametrize("stray", ["kesa/kesa.key.enc", "notes/x.md", "kesa.toml",
                                   "kesa/runs/a.results.csv"])
def test_a_stray_file_in_the_wheel_is_refused(tmp_path, stray):
    dist = _make(tmp_path / "dist", wheel={**GOOD_WHEEL, stray: "x"})
    assert any(stray in p for p in check_dist.check(dist, V))


def test_a_wheel_without_the_kesa_command_is_refused(tmp_path):
    wheel = {**GOOD_WHEEL, f"kesa-{V}.dist-info/entry_points.txt": "[console_scripts]\n"}
    assert any("kesa.cli:main" in p for p in check_dist.check(_make(tmp_path / "d", wheel=wheel), V))


def test_another_version_or_an_extra_file_is_refused(tmp_path):
    dist = _make(tmp_path / "dist")
    assert check_dist.check(dist, "0.1.1")
    (dist / "kesa-0.1.0-py3-none-win_amd64.whl").write_bytes(b"")
    assert check_dist.check(dist, V)


def test_a_link_in_the_source_archive_is_refused(tmp_path):
    dist = _make(tmp_path / "dist")
    with tarfile.open(dist / f"kesa-{V}.tar.gz", "w:gz") as t:
        link = tarfile.TarInfo(f"kesa-{V}/kesa/evil")
        link.type, link.linkname = tarfile.SYMTYPE, "../../etc/passwd"
        t.addfile(link)
    assert any("not a plain file" in p for p in check_dist.check(dist, V))


@pytest.mark.parametrize("stray", ["kesa/../../evil.py", "/etc/evil", "kesa\\evil.py"])
def test_a_path_that_leaves_the_package_is_refused(tmp_path, stray):
    # tar keeps a name as given (zipfile turns "\\" into "/" on Windows)
    dist = _make(tmp_path / "dist", sdist=GOOD_SDIST + [stray])
    assert any("leaves the package" in p for p in check_dist.check(dist, V))
    dist2 = _make(tmp_path / "dist2", wheel={**GOOD_WHEEL, "kesa/../../evil.py": "x"})
    assert any("leaves the package" in p for p in check_dist.check(dist2, V))


def test_a_name_twice_is_refused(tmp_path):
    dist = _make(tmp_path / "dist", sdist=GOOD_SDIST + ["kesa/__init__.py"])
    assert any("more than once" in p for p in check_dist.check(dist, V))


def test_metadata_for_another_version_is_refused(tmp_path):
    dist = _make(tmp_path / "dist", pkg_info=_meta("0.0.9"))
    assert any("PKG-INFO is not for version" in p for p in check_dist.check(dist, V))
    wheel = {**GOOD_WHEEL, f"kesa-{V}.dist-info/METADATA": _meta("0.0.9")}
    dist2 = _make(tmp_path / "dist2", wheel=wheel)
    assert any("METADATA is not for version" in p for p in check_dist.check(dist2, V))
