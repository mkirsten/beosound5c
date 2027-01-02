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
                           currently_playing=AsyncMock(return_value=playing("A")),
                           blocked=False)
    s._last_media, s._last_track_uri = {"title": "A"}, "spotify:track:A"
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
        svc._connect.currently_playing.side_effect = (
            [playing("A")] * 3 + [playing("B")] * 5)     # Spotify catches up
        await svc._next()
        await asyncio.gather(*svc.tasks)
        await svc._poll_connect_now_playing()
    asyncio.run(go())
    assert titles(svc) == ["B"]
    assert not svc._connect_left
    assert svc._connect_position()[1] == 200_000


def test_wrong_guess_is_corrected_at_once(svc):
    """Only the track we left counts as lag; anything else is believed."""
    async def go():
        svc._connect_queue = (track("B"),)
        await svc._next()
        await asyncio.gather(*svc.tasks)     # Spotify still says A
        svc._connect.currently_playing.return_value = playing("C")
        await svc._poll_connect_now_playing()
    asyncio.run(go())
    assert titles(svc) == ["B", "C"]


def test_skip_that_never_happens_shows_the_old_track_again(svc):
    """No timer: after the settle polls, Spotify's word stands."""
    async def go():
        svc._connect_queue = (track("B"),)
        await svc._next()
        await asyncio.gather(*svc.tasks)     # Spotify says A every time
        await svc._poll_connect_now_playing()
    asyncio.run(go())
    assert titles(svc) == ["B", "A"]
    assert not svc._connect_left


def test_rapid_skips_walk_the_queue(svc):
    async def go():
        svc._connect_queue = (track("B"), track("C"))
        await svc._next()
        await svc._next()
        svc._connect.currently_playing.return_value = playing("B")   # intermediate
        await svc._poll_connect_now_playing()
        svc._connect.currently_playing.return_value = playing("A")   # older still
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


def test_failed_skip_while_spotify_is_unavailable_goes_back(svc):
    async def go():
        svc._connect_queue = (track("B"),)
        svc._connect.next.return_value = False
        svc._connect.currently_playing.side_effect = mod.SpotifyUnavailable("HTTP 429")
        await svc._next()
        await asyncio.gather(*svc.tasks)
    asyncio.run(go())
    assert titles(svc) == ["B", "A"]
    assert svc._connect_track_uri == svc._last_track_uri == "spotify:track:A"


def test_blocked_skip_does_not_show_the_next_track(svc):
    async def go():
        svc._connect_queue = (track("B"),)
        svc._connect.blocked = True
        svc._connect.next.return_value = False
        svc._connect.currently_playing.side_effect = mod.SpotifyUnavailable("HTTP 429")
        await svc._next()
        await asyncio.gather(*svc.tasks)
    asyncio.run(go())
    assert titles(svc) == []


def _count_polls(svc, monkeypatch, seconds):
    """Run the poll loop on a fake clock; return how often it asked."""
    clock = [1000.0]
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock[0])

    async def sleep(delay):
        clock[0] += delay
        if clock[0] > 1000.0 + seconds:
            raise asyncio.CancelledError
    monkeypatch.setattr(mod.asyncio, "sleep", sleep)
    asyncio.run(svc._poll_loop())
    return svc._connect.currently_playing.await_count


def test_polls_quickly_while_playing(svc, monkeypatch):
    """A change made in the Spotify app shows within one poll."""
    svc._connect.currently_playing.return_value = playing("A", duration_ms=None)
    assert _count_polls(svc, monkeypatch, 60) >= 60 / mod.POLL_INTERVAL


def test_polls_slowly_after_a_while_paused(svc, monkeypatch):
    svc.state = "paused"
    svc._connect.currently_playing.return_value = playing("A", is_playing=False)
    n = _count_polls(svc, monkeypatch, 3600)
    fast = mod.CONNECT_PAUSED_POLLING / mod.POLL_INTERVAL
    slow = (3600 - mod.CONNECT_PAUSED_POLLING) / mod.CONNECT_PAUSED_INTERVAL
    assert fast < n <= fast + slow + 3


@pytest.mark.parametrize("state,paused", [("playing", True), ("paused", False)])
def test_stop_stops_spotify(svc, state, paused):
    svc.state = state
    svc._connect.pause = AsyncMock(return_value=True)
    svc.player_stop = AsyncMock()
    asyncio.run(svc._stop())
    assert svc._connect.pause.await_count == int(paused)
    assert svc.state == "stopped"
