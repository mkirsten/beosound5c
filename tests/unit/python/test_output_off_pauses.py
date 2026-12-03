"""Short press on power (POST /router/output/off) pauses what plays here."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

import router as router_mod
from lib.source_registry import Source


@pytest.mark.parametrize("state,player,after_off_event,expected", [
    ("playing", "local", False, ["pause"]),
    ("paused", "local", False, []),
    ("playing", "remote", False, []),     # its volume adapter pauses it
    ("playing", "local", True, []),       # long press has already sent "stop"
])
def test_output_off(monkeypatch, state, player, after_off_event, expected):
    async def go():
        r = router_mod.EventRouter()
        source = Source("spotify", set())
        source._state, source.player = state, player
        r.registry._sources["spotify"] = source
        r.registry._active_id = "spotify"
        r._volume = AsyncMock()
        r._forward_to_source = AsyncMock()
        if after_off_event:
            r._off_event_at = router_mod.time.monotonic()
        monkeypatch.setattr(router_mod, "router_instance", r)
        await router_mod.handle_output_off(MagicMock())
        await asyncio.sleep(0.01)
        r._volume.power_off.assert_awaited_once()
        return [c.args[1]["action"] for c in r._forward_to_source.await_args_list]
    assert asyncio.run(go()) == expected
