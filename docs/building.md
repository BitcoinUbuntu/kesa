# Building the Windows app yourself

The Windows installer on the Releases page is built by the GitHub Actions workflow
[`.github/workflows/windows-app.yml`](../.github/workflows/windows-app.yml) when a version
tag (`v0.1.0`) is pushed. It runs the tests, builds the app and the installer, and
attaches both to a draft release with their SHA-256 sums. You can build the same thing
on your own Windows machine.

You need Python 3.11 or newer (3.14 is what the workflow uses) and, for the installer,
[Inno Setup 6](https://jrsoftware.org/isinfo.php) (the workflow uses 6.7.1).

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install --require-hashes --no-deps -r packaging\build-setuptools.txt
pip install --require-hashes --no-deps --no-build-isolation -r packaging\build-requirements.txt   # exact versions, hash-checked
pip install --no-deps --no-build-isolation -e .
python -m pytest -q                                        # the offline test suite
pyinstaller --noconfirm --clean packaging\kesa.spec        # -> dist\Kesa\KesaApp.exe + kesa.exe
& "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe" /DAppVersion=0.1.0 packaging\kesa.iss   # -> dist\installer\
```

What's in `packaging/`:

| File | What it is for |
|------|----------------|
| `kesa.spec` | The PyInstaller recipe: one folder with `KesaApp.exe` (the window) and `kesa.exe` (the command line), sharing one runtime |
| `kesa.iss` | The Inno Setup script for the installer: per user, no admin, puts `kesa` on your PATH, never touches your settings in `%APPDATA%\Kesa` |
| `installer-licence.txt` | The installer's licence page: a short risk notice, then the MIT licence from `LICENSE` word for word |
| `kesa_app.py`, `kesa_cli.py` | The two entry points PyInstaller builds |
| `make_notices.py` | Writes `THIRD-PARTY-NOTICES.txt` into the app folder: the licences of Python and every bundled library (the spec runs it) |
| `make_icon.py` | Makes `kesa/static/kesa.ico` from `icon.svg` (only needed if the icon changes) |
| `build-requirements.txt` | The pinned build tools, each with its PyPI SHA-256 hashes (pip refuses any other file) |
| `build-setuptools.txt` | setuptools, pinned and hashed the same way, installed first so every package builds with it |
| `check_dist.py` | Checks the PyPI files before they are uploaded: one source archive and one wheel for this version, nothing but the package |

The version comes from `kesa/__init__.py`. For a release, bump it there, then tag that
commit `vX.Y.Z`; the workflow refuses a tag that doesn't match.

The installer isn't code-signed yet, so Windows SmartScreen warns about it (see the
README). Signing through the SignPath Foundation is planned.

## The PyPI package

The same version tag also runs [`.github/workflows/pypi.yml`](../.github/workflows/pypi.yml).
It runs the tests, builds the source archive and the wheel with nothing but the pinned
setuptools, and checks them with `packaging/check_dist.py`. Then it waits for a
maintainer's approval (the repository's `pypi` environment) and publishes with PyPI's
trusted publishing, so no upload token is stored anywhere. A version on PyPI can never be
replaced: check the build before approving.
