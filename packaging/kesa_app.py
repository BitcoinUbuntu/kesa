"""The frozen app's entry point (PyInstaller builds KesaApp.exe from this)."""

from kesa.desktop import main

if __name__ == "__main__":
    raise SystemExit(main())
