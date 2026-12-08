"""Spotify Connect track changes: what reaches the display, and when."""

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from lib.source_base import _action_ts_ctx
from sources.spotify import service as mod
from sources.spotify.service import SpotifyService


def track(name, **over):
    return {"uri": f"spotify:track:{name}", "title": name, "artist": "", "album": "",
            "artwork": "", "duration_ms": 200_000, **over}


def playing(name, **over):
    return {**track(name), "is_playing": True, "position_ms": 1000,
            "read_at": time.monotonic(), **over}


@pytest.fixture
def svc(monkeypatch):
    monkeypatch.setattr(mod, "CONNECT_SETTLE_INTERVAL", 0.01)
    s = SpotifyService.__new__(SpotifyService)
    s._connect_mode = True
    s._connect_track_uri = "spotify:track:A"
    s._connect = MagicMock(next=AsyncMock(return_value=True),
                           previous=AsyncMock(return_value=True),
                           queue=AsyncMock(return_value=None),
                           currently_playing=AsyncMock(return_value=playing("A")))
    s._canvas = MagicMock(configured=False)
    s._canvas.get_cached.return_value = ""
    s.state, s._track_gen, s._action_ts = "playing", 0, 0.0
    s._poll_task = None
    s._save_last_played = MagicMock()
    s.register = AsyncMock()
    s.shown = []
    s.tasks = []

    async def post(title="", **kw):
        s.shown.append((title, _action_ts_ctx.get() or s._action_ts))
    s.post_media_update = post
    s._spawn = lambda coro, name=None: s.tasks.append(asyncio.create_task(coro))
    return s


def titles(s):
    return [t for t, _ in s.shown]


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


def test_skip_shows_next_track_without_waiting_for_spotify(svc):
    async def go():
        svc._connect_queue = (track("B"),)
        sent = asyncio.Event()

        async def slow_next():
            await sent.wait()
            return True
        svc._connect.next = slow_next
        skip = asyncio.create_task(svc._next())
        await asyncio.sleep(0.02)
        assert titles(svc) == ["B"]
        sent.set()
        await skip
        for t in svc.tasks:
            t.cancel()
    asyncio.run(go())


def test_lagging_poll_does_not_bring_the_old_track_back(svc):
    async def go():
        svc._connect_queue = (track("B"),)
        await svc._next()
        await asyncio.gather(*svc.tasks)     # Spotify still says A
        await svc._poll_connect_now_playing()
    asyncio.run(go())
    assert titles(svc) == ["B"]
    assert svc._connect_position()[1] == 200_000


def test_wrong_guess_is_corrected_after_the_hold(svc):
    async def go():
        svc._connect_queue = (track("B"),)
        await svc._next()
        await asyncio.gather(*svc.tasks)
        svc._connect_hold_until = time.monotonic() - 1
        svc._connect.currently_playing.return_value = playing("C")
        await svc._poll_connect_now_playing()
    asyncio.run(go())
    assert titles(svc) == ["B", "C"]


def test_rapid_skips_walk_the_queue(svc):
    async def go():
        svc._connect_queue = (track("B"), track("C"))
        await svc._next()
        await svc._next()
        svc._connect.currently_playing.return_value = playing("B")   # intermediate
        await svc._poll_connect_now_playing()
        for t in svc.tasks:
            t.cancel()
    asyncio.run(go())
    assert titles(svc) == ["B", "C"]


def test_failed_skip_shows_what_is_playing(svc):
    async def go():
        svc._connect_queue = (track("B"),)
        svc._connect.next.return_value = False
        await svc._next()
        await asyncio.gather(*svc.tasks)
    asyncio.run(go())
    assert titles(svc)[-1] == "A"


def test_skip_without_a_known_next_track_polls_until_it_changes(svc):
    svc._connect.currently_playing.side_effect = [
        playing("A"), playing("A"), playing("Z")]

    async def go():
        await svc._prev()
        while svc.tasks:
            await svc.tasks.pop()
    asyncio.run(go())
    assert titles(svc) == ["Z"]


def test_queue_about_another_track_is_discarded(svc):
    svc._connect.queue.return_value = ("spotify:track:OLD", [track("B")])
    asyncio.run(svc._connect_refresh_queue())
    assert svc._connect_queue == ()
    svc._connect.queue.return_value = ("spotify:track:A", [track("B")])
    asyncio.run(svc._connect_refresh_queue())
    assert titles(svc) == [] and svc._connect_queue[0]["title"] == "B"
