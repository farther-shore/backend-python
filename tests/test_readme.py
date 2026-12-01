from __future__ import annotations

import re
from pathlib import Path

import pytest

README = (Path(__file__).parent.parent / "README.md").read_text()
BLOCKS = re.findall(r"```python\n(.*?)```", README, flags=re.DOTALL)


def test_the_readme_has_examples() -> None:
    assert len(BLOCKS) >= 20


@pytest.mark.parametrize("block", BLOCKS, ids=lambda block: block.strip().splitlines()[0][:50])
def test_readme_examples_are_valid_python(block: str) -> None:
    compile(block, "README.md", "exec")


def test_readme_names_exist() -> None:
    """Every name an example imports from the SDK is really exported."""
    import importlib

    for module, names in re.findall(
        r"^from (farthershore_backend[\w.]*) import \(?([\w, \n]+?)\)?$", README, flags=re.MULTILINE
    ):
        loaded = importlib.import_module(module)
        for name in filter(None, (part.strip() for part in names.replace("\n", " ").split(","))):
            assert hasattr(loaded, name), f"{module}.{name}"
