"""Undelivered APIs cannot be imported through the public package."""

import subprocess
import sys


def test_product_api_is_private_in_fresh_process() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import farthershore_backend
try:
    from farthershore_backend import events
except ImportError:
    pass
else:
    raise AssertionError("events is publicly importable")
assert not hasattr(farthershore_backend.Context, "track")
assert not hasattr(farthershore_backend.Context, "cost")
""",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
