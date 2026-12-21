"""Spotify Connect now-playing poll: what reaches the display."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from lib.source_base import _action_ts_ctx
from sources.spotify import service as mod
from sources.spotify.service import SpotifyService


def playing(name, **over):
    return {"uri": f"spotify:track:{name}", "title": name, "artist": "", "album": "",
            "artwork": "", "is_playing": True, **over}


@pytest.fixture
def svc():
    s = SpotifyService.__new__(SpotifyService)
    s._connect_mode = True
    s._connect_track_uri = "spotify:track:A"
    s._connect = MagicMock(currently_playing=AsyncMock(return_value=playing("A")))
    s._last_track_uri = "spotify:track:A"
    s._canvas = MagicMock(configured=False)
    s._canvas.get_cached.return_value = ""
    s.state, s._track_gen, s._action_ts = "playing", 0, 0.0
    s._poll_task = None
    s._save_last_played = MagicMock()
    s.register = AsyncMock()
    s.shown = []

    async def post(title="", **kw):
        s.shown.append((title, _action_ts_ctx.get() or s._action_ts))
    s.post_media_update = post
    s._spawn = lambda coro, name=None: coro.close()   # the queue isn't tested here
    return s


def test_poll_posts_with_the_latest_commands_timestamp(svc):
    """The poll task used to keep the ts of the command that started it, and
    the router dropped its track changes after any later skip."""
    async def go():
        _action_ts_ctx.set(100.0)
        svc._start_polling()
        svc._action_ts = 200.0          # a later command
        svc._connect.currently_playing.return_value = playing("B")
        await asyncio.sleep(0.05)
        svc._poll_task.cancel()
    asyncio.run(go())
    assert svc.shown == [("B", 200.0)]


def test_unavailable_is_not_paused(svc):
    """A 429 marked the source paused, and auto-standby cut the speakers."""
    svc._connect.currently_playing.side_effect = mod.SpotifyUnavailable("HTTP 429")
    asyncio.run(svc._poll_connect_now_playing())
    assert svc.state == "playing"
    svc.register.assert_not_awaited()


def test_nothing_playing_is_paused(svc):
    svc._connect.currently_playing.return_value = None
    asyncio.run(svc._poll_connect_now_playing())
    assert svc.state == "paused"
