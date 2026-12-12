from __future__ import annotations

import json
import re
from pathlib import Path

import farthershore_backend

ROOT = Path(__file__).parent.parent


def test_the_version_matches_the_release_file() -> None:
    release = json.loads((ROOT / "release.json").read_text())
    assert release["name"] == "backend-python"
    assert farthershore_backend.__version__ == release["version"]
    assert re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", release["version"])


def test_the_package_metadata_takes_its_version_from_the_same_place() -> None:
    """The release tooling reads only release.json, so the three must agree."""
    import importlib.metadata

    pyproject = (ROOT / "pyproject.toml").read_text()
    assert 'dynamic = ["version"]' in pyproject
    assert 'path = "src/farthershore_backend/_version.py"' in pyproject
    release = json.loads((ROOT / "release.json").read_text())
    assert importlib.metadata.version("farthershore-backend") == release["version"]


def test_the_standalone_repository_workflows_ship_with_the_source() -> None:
    workflows = ROOT / ".github" / "workflows"
    assert (workflows / "ci.yml").exists()
    release = (workflows / "release.yml").read_text()
    assert "secrets." not in release
    assert release.count("id-token: write") == 1
    assert "environment: release" in release


def test_the_changelog_names_the_version() -> None:
    headings = re.findall(
        r"^## \[(\d+\.\d+\.\d+)\] - \d{4}-\d{2}-\d{2}$",
        (ROOT / "CHANGELOG.md").read_text(),
        re.M,
    )
    assert headings[0] == farthershore_backend.__version__


def test_everything_exported_exists() -> None:
    for name in farthershore_backend.__all__:
        assert hasattr(farthershore_backend, name), name
