"""Undelivered APIs cannot be imported through the public package; track is delivered."""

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
assert callable(farthershore_backend.Context.track)
assert callable(farthershore_backend.Context.track_async)
assert callable(farthershore_backend.Client.track)
assert callable(farthershore_backend.Client.track_async)
assert not hasattr(farthershore_backend.Context, "_track")
assert not hasattr(farthershore_backend.Context, "cost")
""",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
