"""The access token after the computer has slept (spotify_auth.py)."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from sources.spotify import spotify_auth, spotify_connect


@pytest.fixture
def auth(monkeypatch):
    """A SpotifyAuth holding token "old"; refreshing gives "new"."""
    refresh = MagicMock(return_value=(
        "client", "refresh", {"access_token": "new", "expires_in": 3600}))
    monkeypatch.setattr(spotify_auth, "_refresh_under_file_lock", refresh)
    a = spotify_auth.SpotifyAuth()
    a.set_credentials("client", "refresh", access_token="old")
    a.refresh = refresh
    return a


def _connect(auth, answers):
    """answers: token -> HTTP status."""
    c = spotify_connect.SpotifyConnect(auth)
    c.used = []

    def request(method, url, *, headers, **kw):
        token = headers["Authorization"].removeprefix("Bearer ")
        c.used.append(token)
        resp = MagicMock(status=answers[token], headers={}, text=AsyncMock(return_value=""))
        return MagicMock(__aenter__=AsyncMock(return_value=resp),
                         __aexit__=AsyncMock(return_value=None))
    c._get_session = lambda: MagicMock(request=request)
    return c


def test_token_runs_out_while_the_computer_sleeps(auth, monkeypatch):
    if not hasattr(spotify_auth.time, "CLOCK_BOOTTIME"):
        pytest.skip("no suspend-aware clock here")
    assert asyncio.run(auth.get_token()) == "old"
    # Suspend: CLOCK_BOOTTIME moves on, time.monotonic() doesn't.
    real = spotify_auth.time.clock_gettime
    monkeypatch.setattr(spotify_auth.time, "clock_gettime",
                        lambda clock: real(clock) + 14 * 3600)
    assert auth.token_seconds_left == 0
    assert asyncio.run(auth.get_token()) == "new"


def test_refused_token_is_replaced_and_the_request_repeated(auth):
    c = _connect(auth, {"old": 401, "new": 204})
    assert asyncio.run(c._req("PUT", "/me/player/play"))[0] == 204
    assert c.used == ["old", "new"]


def test_refused_again_does_not_loop(auth):
    c = _connect(auth, {"old": 401, "new": 401})

    async def go():
        for _ in range(3):
            assert (await c._req("GET", "/me/player"))[0] == 401
    asyncio.run(go())
    assert auth.refresh.call_count == 1
    assert c.used == ["old", "new", "new", "new"]


def test_rejecting_an_already_replaced_token_keeps_the_new_one(auth):
    auth.reject_token("older")
    assert asyncio.run(auth.get_token()) == "old"
    auth.refresh.assert_not_called()
