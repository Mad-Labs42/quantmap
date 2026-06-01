from __future__ import annotations

import tomllib
from pathlib import Path


def test_pyproject_includes_importable_src_subpackages() -> None:
    repo_root = Path(__file__).resolve().parent
    pyproject = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    configured_packages = set(pyproject["tool"]["setuptools"]["packages"])

    importable_src_packages = {
        f"src.{path.parent.name}"
        for path in (repo_root / "src").glob("*/__init__.py")
    }

    assert importable_src_packages <= configured_packages
