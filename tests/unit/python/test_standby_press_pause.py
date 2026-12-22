"""Short press on the standby button pauses what plays here
(POST /router/pause_local); /router/output/off only powers off."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

import router as router_mod
from lib.source_registry import Source


def _router(monkeypatch, state, player):
    r = router_mod.EventRouter()
    source = Source("spotify", set())
    source._state, source.player = state, player
    r.registry._sources["spotify"] = source
    r.registry._active_id = "spotify"
    r._volume = AsyncMock()
    r._forward_to_source = AsyncMock()
    monkeypatch.setattr(router_mod, "router_instance", r)
    return r


def _sent(r):
    return [c.args[1]["action"] for c in r._forward_to_source.await_args_list]


@pytest.mark.parametrize("state,player,expected", [
    ("playing", "local", ["pause"]),
    ("paused", "local", []),
    ("playing", "remote", []),     # its volume adapter pauses it
])
def test_pause_local(monkeypatch, state, player, expected):
    async def go():
        r = _router(monkeypatch, state, player)
        await router_mod.handle_pause_local(MagicMock())
        await asyncio.sleep(0.01)
        return _sent(r)
    assert asyncio.run(go()) == expected


def test_output_off_does_not_pause(monkeypatch):
    """HA's screen_off and an off event's screen_off come here too."""
    async def go():
        r = _router(monkeypatch, "playing", "local")
        await router_mod.handle_output_off(MagicMock())
        await asyncio.sleep(0.01)
        r._volume.power_off.assert_awaited_once()
        return _sent(r)
    assert asyncio.run(go()) == []


def test_short_press_pauses_then_powers_off(monkeypatch):
    import input as input_mod
    calls = []

    async def fake_post(url):
        calls.append(url)

    monkeypatch.setattr(input_mod, "_output_power", fake_post)
    asyncio.run(input_mod._standby_press_off())
    assert calls == [input_mod.ROUTER_PAUSE_LOCAL, input_mod.ROUTER_OUTPUT_OFF]
