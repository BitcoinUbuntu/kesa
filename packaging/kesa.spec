# PyInstaller spec for the Windows desktop app.
#
#   pyinstaller --noconfirm --clean packaging/kesa.spec
#
# Builds one folder, dist/Kesa, with two programs sharing one runtime:
#   KesaApp.exe  the app in its own window (windowed, no console)
#   kesa.exe     the command line: kesa pay / split / key / resolve / serve
# plus the package's static files (wordmark, icons, IBM Plex fonts + OFL) and
# THIRD-PARTY-NOTICES.txt (the licences of everything bundled).
# (Not Kesa.exe + kesa.exe: Windows file names ignore case, so they would clash.)
# One folder, not one file: it starts faster (nothing unpacked to a temp folder
# on every launch) and is less often flagged by antivirus. The installer
# (packaging/kesa.iss) wraps this folder.
import sys
from pathlib import Path

ROOT = Path(SPECPATH).parent
sys.path.insert(0, str(ROOT))
from kesa import __version__  # noqa: E402

from PyInstaller.utils.win32.versioninfo import (  # noqa: E402
    FixedFileInfo, StringFileInfo, StringStruct, StringTable, VarFileInfo,
    VarStruct, VSVersionInfo)

_nums = tuple(int(p) for p in __version__.split(".")[:3]) + (0,)
def _version(desc, filename):
    return VSVersionInfo(
        ffi=FixedFileInfo(filevers=_nums, prodvers=_nums),
        kids=[
            StringFileInfo([StringTable("040904B0", [
                StringStruct("ProductName", "Kesa"),
                StringStruct("FileDescription", desc),
                StringStruct("FileVersion", __version__),
                StringStruct("ProductVersion", __version__),
                StringStruct("OriginalFilename", filename),
                StringStruct("LegalCopyright", "MIT licence"),
            ])]),
            VarFileInfo([VarStruct("Translation", [1033, 1200])]),
        ])


from PyInstaller.utils.hooks import collect_submodules  # noqa: E402

# Backends are imported by name at run time (kesa/backends/__init__.py uses
# importlib), which PyInstaller can't see: ship every kesa module explicitly.
HIDDEN = collect_submodules("kesa")

ICON = str(ROOT / "kesa" / "static" / "kesa.ico")
# The app never uses these; leaving them out keeps the folder small. _pytest
# and setuptools come in only through PyInstaller's hooks, never from Kesa.
EXCLUDES = ["tkinter", "pytest", "_pytest", "PIL", "setuptools", "pkg_resources"]

app = Analysis(
    [str(ROOT / "packaging" / "kesa_app.py")],
    pathex=[str(ROOT)],
    datas=[(str(ROOT / "kesa" / "static"), "kesa/static")],
    hiddenimports=HIDDEN,
    excludes=EXCLUDES,
)
cli = Analysis(
    [str(ROOT / "packaging" / "kesa_cli.py")],
    pathex=[str(ROOT)],
    datas=[(str(ROOT / "kesa" / "static"), "kesa/static")],
    # `kesa app` from the command line opens the window too, so pywebview stays.
    hiddenimports=HIDDEN,
    excludes=EXCLUDES,
)
app_exe = EXE(
    PYZ(app.pure), app.scripts, [],
    exclude_binaries=True,
    name="KesaApp",
    icon=ICON,
    version=_version("Kesa", "KesaApp.exe"),   # the name Task Manager shows
    console=False,
    upx=False,
)
cli_exe = EXE(
    PYZ(cli.pure), cli.scripts, [],
    exclude_binaries=True,
    name="kesa",
    icon=ICON,
    version=_version("Kesa command line", "kesa.exe"),
    console=True,
    upx=False,
)
coll = COLLECT(app_exe, cli_exe, app.binaries, app.datas, cli.binaries, cli.datas,
               name="Kesa", upx=False)

# The licences of everything bundled, beside the programs (packaging/make_notices.py).
import runpy  # noqa: E402
runpy.run_path(str(ROOT / "packaging" / "make_notices.py"),
               run_name="kesa_notices")["write_notices"](Path(DISTPATH) / "Kesa")
