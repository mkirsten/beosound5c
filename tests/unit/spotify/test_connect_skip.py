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


def test_web_api_is_asked_rarely_while_playing(svc, monkeypatch):
    svc._connect.currently_playing.return_value = playing("A", duration_ms=None)
    assert _count_polls(svc, monkeypatch, 3600) <= 125


def test_a_wrong_answer_just_after_starting_is_soon_corrected(svc, monkeypatch):
    svc._connect_fast_until = 1000.0 + mod.CONNECT_FAST_POLLING
    svc._connect.currently_playing.side_effect = [None, None, playing("A")] + [
        mod.SpotifyUnavailable("stop")] * 99
    _count_polls(svc, monkeypatch, 10)
    assert svc.state == "playing"


def test_starting_wakes_a_waiting_poll(svc):
    async def go():
        svc._start_polling()
        await asyncio.sleep(0.02)
        first = svc._poll_task
        svc._start_polling()
        await asyncio.sleep(0.02)
        assert first.done() and not svc._poll_task.done()
        assert svc._connect_fast_until > time.monotonic() + 10
        svc._poll_task.cancel()
    asyncio.run(go())
    assert svc._connect.currently_playing.await_count == 2


def test_web_api_is_left_alone_after_a_while_paused(svc, monkeypatch):
    svc.state = "paused"
    svc._connect.currently_playing.return_value = playing("A", is_playing=False)
    assert _count_polls(svc, monkeypatch, 3600) <= 13


@pytest.mark.parametrize("state,paused", [("playing", True), ("paused", False)])
def test_stop_stops_spotify(svc, state, paused):
    svc.state = state
    svc._connect.pause = AsyncMock(return_value=True)
    svc.player_stop = AsyncMock()
    asyncio.run(svc._stop())
    assert svc._connect.pause.await_count == int(paused)
    assert svc.state == "stopped"


def test_pausing_in_the_app_reaches_the_playing_view(svc):
    """It kept "playing", so a music video ran on against a clock that stood."""
    states = []

    async def post(title="", state="", reason="", **kw):
        states.append((title, state, reason))
    svc.post_media_update = post

    async def go():
        for is_playing in (True, False, False, True):
            svc._connect.currently_playing.return_value = playing("A", is_playing=is_playing)
            await svc._poll_connect_now_playing()
    asyncio.run(go())
    assert states == [("A", "paused", "update"), ("A", "playing", "update")]
