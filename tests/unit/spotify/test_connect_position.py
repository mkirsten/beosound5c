"""Spotify Connect playback position (GET /position on the Spotify source)."""

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from sources.spotify.service import POSITION_MAX_AGE, SpotifyService
from sources.spotify.spotify_connect import SpotifyConnect


def _service(age=0.0, **over):
    svc = SpotifyService.__new__(SpotifyService)
    svc._connect_mode = True
    svc._connect_reading = {"is_playing": True, "position_ms": 60_000,
                            "duration_ms": 200_000,
                            "read_at": time.monotonic() - age, **over}
    return svc


def test_position_advances_while_playing():
    pos, dur, playing = _service(age=2)._connect_position()
    assert pos == pytest.approx(62_000, abs=100)
    assert (dur, playing) == (200_000, True)


def test_position_stands_still_while_paused():
    assert _service(age=2, is_playing=False)._connect_position()[0] == 60_000


def test_position_stops_at_the_end():
    assert _service(age=2, position_ms=199_500)._connect_position()[0] == 200_000


@pytest.mark.parametrize("over", [{"position_ms": None}, {"duration_ms": None}])
def test_unknown_position(over):
    assert _service(**over)._connect_position() is None


def test_stale_reading_is_dropped():
    assert _service(age=POSITION_MAX_AGE + 1)._connect_position() is None


def test_unsupported_outside_connect_mode():
    svc = _service()
    svc._connect_mode = False
    assert svc._connect_position() is None


def test_currently_playing_reports_position():
    conn = SpotifyConnect(auth=None)

    async def req(*_a, **_k):
        return 200, {"is_playing": True, "progress_ms": 1234,
                     "item": {"name": "T", "uri": "spotify:track:x",
                              "duration_ms": 200_000}}
    conn._req = req
    np = asyncio.run(conn.currently_playing())
    assert (np["position_ms"], np["duration_ms"]) == (1234, 200_000)
    assert abs(time.monotonic() - np["read_at"]) < 1


def test_seek_moves_the_position_at_once():
    s = SpotifyService.__new__(SpotifyService)
    s._connect_mode, s._connect_track_uri = True, "spotify:track:A"
    s._connect_reading = {"position_ms": 1000, "duration_ms": 200_000,
                          "is_playing": False, "read_at": time.monotonic()}
    s._connect = MagicMock(seek=AsyncMock(return_value=True))
    assert asyncio.run(s._seek(90_000))
    s._connect.seek.assert_awaited_once_with(90_000)
    assert s._connect_position()[0] == 90_000
    s._connect.seek.return_value = False
    assert not asyncio.run(s._seek(10)) and s._connect_position()[0] == 90_000
    assert not asyncio.run(s._seek("10")) and not asyncio.run(s._seek(None))
    s._connect_reading = None
    assert not asyncio.run(s._seek(10))
