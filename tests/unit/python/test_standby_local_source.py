"""Auto-standby must not switch the speakers off while music is playing."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

import router as router_mod
from lib.source_registry import Source


async def run_loop_once(source_state=None, source_player="local", player_active=False):
    """Run one idle check; return the router with its actions mocked."""
    r = router_mod.EventRouter()
    if source_state:
        source = Source("spotify", set())
        source._state = source_state
        source.player = source_player
        r.registry._sources["spotify"] = source
        r.registry._active_id = "spotify"
    r._is_player_active = AsyncMock(return_value=player_active)
    r._player_stop = AsyncMock()
    r._screen_off = AsyncMock()
    r._volume = AsyncMock()
    r._last_activity = router_mod.time.monotonic() - 34 * 60

    real_sleep = asyncio.sleep
    with patch.object(router_mod, "cfg", return_value=30), \
            patch.object(router_mod.asyncio, "sleep",
                         AsyncMock(side_effect=[None, asyncio.CancelledError])):
        with pytest.raises(asyncio.CancelledError):
            await r._auto_standby_loop()
    await real_sleep(0.01)
    return r


@pytest.mark.parametrize("state,player,player_active,expect_off", [
    ("playing", "local", False, False),    # the player says "stopped"
    ("paused", "local", False, True),
    ("available", "local", False, True),
    (None, "local", False, True),
    (None, "local", True, False),          # the player's own playback
    ("playing", "remote", False, True),    # a network player is the authority
    ("playing", "remote", True, False),
])
def test_auto_standby(state, player, player_active, expect_off):
    r = asyncio.run(run_loop_once(state, player, player_active))
    assert r._volume.power_off.await_count == int(expect_off)
    assert r._screen_off.await_count == int(expect_off)
    assert r._player_stop.await_count == int(expect_off)
    assert r._standby_dispatched is expect_off


def test_source_that_is_not_active_does_not_count():
    r = router_mod.EventRouter()
    source = Source("spotify", set())
    source._state = "playing"
    r.registry._sources["spotify"] = source
    assert r._is_local_source_playing() is False
