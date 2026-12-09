"""No player may shadow a PlayerBase HTTP route handler by accident.

PlayerBase registers its routes as bound methods (``self._handle_state`` for
GET /player/state), so a subclass method of the same name silently becomes
the route handler. MozartPlayer once named its playback-event method
``_handle_state(state)``: every router poll fed the HTTP request in as a
playback state, blanking PLAYING every 3 s and breaking SPEAKERS (#28).

An override is fine if it is still a route handler: (self, request).
"""
from __future__ import annotations

import importlib
import inspect
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "services"))
sys.modules.setdefault("hid", type(sys)("hid"))

from lib.player_base import PlayerBase  # noqa: E402

PLAYERS = ["sonos", "local", "bluesound", "heos", "wiim", "mozart", "ase"]


def _route_handlers():
    return {name for name, fn in vars(PlayerBase).items()
            if name.startswith("_handle_") and inspect.iscoroutinefunction(fn)
            and list(inspect.signature(fn).parameters) == ["self", "request"]}


@pytest.mark.parametrize("name", PLAYERS)
def test_player_keeps_route_handler_signatures(name):
    try:
        mod = importlib.import_module(f"players.{name}")
    except ModuleNotFoundError as e:
        pytest.skip(f"optional dependency missing: {e.name}")
    except SystemExit:
        # sonos.py exits at import when soco isn't installed.
        pytest.skip(f"players.{name} can't load here (missing dependency)")
    classes = [c for c in vars(mod).values()
               if inspect.isclass(c) and issubclass(c, PlayerBase) and c is not PlayerBase]
    assert classes
    handlers = _route_handlers()
    assert "_handle_state" in handlers
    for cls in classes:
        for attr in handlers & set(vars(cls)):
            params = list(inspect.signature(vars(cls)[attr]).parameters)
            assert params == ["self", "request"], (
                f"{cls.__name__}.{attr}{params} shadows PlayerBase's route "
                f"handler of the same name; rename it")
