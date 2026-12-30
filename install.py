"""Install a trusted local wheel or package it as a single-file offline installer."""

from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))
    from thinkrelay.installer import install

    raise SystemExit(install(sys.argv[1:]))
