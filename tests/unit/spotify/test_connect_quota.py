"""Spotify telling us to stop asking (429)."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from sources.spotify import spotify_connect as mod


def _connect(status, headers=None, body=""):
    c = mod.SpotifyConnect(MagicMock(get_token=AsyncMock(return_value="t")))
    resp = MagicMock(status=status, headers=headers or {}, text=AsyncMock(return_value=body))
    cm = MagicMock(__aenter__=AsyncMock(return_value=resp), __aexit__=AsyncMock(return_value=None))
    c.session = MagicMock(request=MagicMock(return_value=cm))
    c._get_session = lambda: c.session
    return c


@pytest.mark.parametrize("header,seconds", [("5532", 5532), (None, 60), ("soon", 60)])
def test_429_stops_requests_for_as_long_as_spotify_says(monkeypatch, header, seconds):
    clock = [100.0]
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock[0])
    c = _connect(429, {"Retry-After": header} if header else {})

    async def go():
        for _ in range(5):
            assert (await c._req("GET", "/me/player"))[0] == 429
        assert c.session.request.call_count == 1 and c.blocked
        clock[0] += seconds + 1
        assert not c.blocked
        await c._req("GET", "/me/player")
        assert c.session.request.call_count == 2
    asyncio.run(go())


@pytest.mark.parametrize("status", [0, 401, 429, 500, 503])
def test_refusal_is_not_nothing_playing(status):
    c = mod.SpotifyConnect(None)
    c._req = AsyncMock(return_value=(status, None))
    with pytest.raises(mod.SpotifyUnavailable):
        asyncio.run(c.currently_playing())


def test_204_is_nothing_playing():
    c = mod.SpotifyConnect(None)
    c._req = AsyncMock(return_value=(204, None))
    assert asyncio.run(c.currently_playing()) is None
