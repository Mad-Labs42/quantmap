from __future__ import annotations

import tomllib
from pathlib import Path


def test_pyproject_lists_importable_src_subpackages() -> None:
    """Static package lists must include every importable src/* subpackage."""
    root = Path(__file__).resolve().parent
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    configured = set(pyproject["tool"]["setuptools"]["packages"])

    importable_src_packages = {
        f"src.{path.name}"
        for path in (root / "src").iterdir()
        if path.is_dir() and (path / "__init__.py").exists()
    }

    assert importable_src_packages <= configured
