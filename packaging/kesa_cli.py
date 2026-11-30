"""The frozen command line's entry point (PyInstaller builds kesa.exe from this):
kesa pay / split / key / resolve / serve / app, as with a pip install."""

from kesa.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
