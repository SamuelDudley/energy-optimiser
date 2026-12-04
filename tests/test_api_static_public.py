"""Every dashboard static file must be reachable without auth.

The page loads its scripts before anyone is signed in, and an ES module
that 401s takes every module importing it down with it. The public-path
list is maintained by hand, so check it covers the directory.
"""

from __future__ import annotations

from pathlib import Path

from optimiser.api.server import _PUBLIC_PATHS

STATIC = Path(__file__).resolve().parent.parent / "src/optimiser/api/static"


def test_every_static_script_and_stylesheet_is_public() -> None:
    files = sorted(p.name for p in STATIC.iterdir() if p.suffix in {".js", ".css"})

    missing = [f for f in files if f"/dashboard/static/{f}" not in _PUBLIC_PATHS]

    assert missing == []


def test_every_static_script_and_stylesheet_is_served() -> None:
    # The handler serves only files named in _STATIC_FILES; anything else
    # is a 404, which breaks every module importing it just as a 401 does.
    from optimiser.api.handlers.dashboard import _STATIC_FILES

    files = sorted(p.name for p in STATIC.iterdir() if p.suffix in {".js", ".css"})

    assert [f for f in files if f not in _STATIC_FILES] == []
