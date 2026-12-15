"""POST /router/seek and /player/seek."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

import router as router_module
from lib.endpoints import PLAYER_SEEK
from lib.player_base import PlayerBase


def _request(body):
    async def read():
        if isinstance(body, Exception):
            raise body
        return body
    return MagicMock(json=read)


class _Session:
    def __init__(self, answers):
        self.answers, self.asked = answers, []

    def post(self, url, json, timeout):
        self.asked.append((url, json))
        answer = self.answers.get(url)
        if answer is None:
            raise OSError("down")
        resp = MagicMock(status=200, json=AsyncMock(return_value=answer))
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=resp)
        ctx.__aexit__ = AsyncMock(return_value=False)
        return ctx


SOURCE = "http://source/command"


def _ask(monkeypatch, body, answers):
    fake = MagicMock(_session=_Session(answers))
    fake.registry.active_source.command_url = SOURCE
    monkeypatch.setattr(router_module, "router_instance", fake)
    r = asyncio.run(router_module.handle_seek(_request(body)))
    return r.status, fake._session.asked


def test_the_player_first(monkeypatch):
    status, asked = _ask(monkeypatch, {"position_ms": 5000.4}, {PLAYER_SEEK: {"seeked": True}})
    assert (status, asked) == (200, [(PLAYER_SEEK, {"position_ms": 5000})])


@pytest.mark.parametrize("player", [{PLAYER_SEEK: {"seeked": False}}, {}])
def test_then_the_source(monkeypatch, player):
    status, asked = _ask(monkeypatch, {"position_ms": 5000},
                         {**player, SOURCE: {"status": "ok", "seeked": True}})
    assert status == 200
    assert asked[1] == (SOURCE, {"command": "seek", "position_ms": 5000})


def test_a_source_that_does_not_know_seek(monkeypatch):
    status, _ = _ask(monkeypatch, {"position_ms": 5000},
                     {SOURCE: {"status": "ok", "state": "playing"}})
    assert status == 409


@pytest.mark.parametrize("body", [
    {}, {"position_ms": "5"}, {"position_ms": True}, {"position_ms": -1},
    {"position_ms": float("nan")}, {"position_ms": 1e12}, [], ValueError()])
def test_nonsense(monkeypatch, body):
    status, asked = _ask(monkeypatch, body, {})
    assert (status, asked) == (400, [])


def _player(position, can_seek=True):
    class Player(PlayerBase):
        async def get_position(self):
            return position
    if can_seek:
        Player.seek = AsyncMock(return_value=True)
    Player.__abstractmethods__ = frozenset()
    p = Player.__new__(Player)
    p._current_playback_state = "playing"
    p._cors_headers = lambda: {}
    return p


def _json(resp):
    return json.loads(resp.text)


def test_player_moves_only_what_it_can_see():
    p = _player((1000, 2000))
    assert _json(asyncio.run(p._handle_seek(_request({"position_ms": 500})))) == {"seeked": True}
    p = _player(None)
    assert _json(asyncio.run(p._handle_seek(_request({"position_ms": 500})))) == {"seeked": False}
    type(p).seek.assert_not_awaited()


def test_player_says_whether_it_can():
    assert _json(asyncio.run(_player((1, 2))._handle_position(None)))["seekable"] is True
    p = _player((1, 2), can_seek=False)
    assert _json(asyncio.run(p._handle_position(None)))["seekable"] is False
    assert _json(asyncio.run(p._handle_seek(_request({"position_ms": 1})))) == {"seeked": False}
