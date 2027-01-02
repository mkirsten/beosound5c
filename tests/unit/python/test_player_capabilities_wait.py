"""Sources ask the player for its capabilities once at startup: a player
service that isn't up yet must not read as "no capabilities" (after a cold
boot Spotify then couldn't play for the whole session)."""

import asyncio
import sys
from unittest.mock import AsyncMock

import pytest

from lib.source_base import SourceBase

# The module SourceBase came from: other tests re-import lib.source_base, after
# which "from lib import source_base" can be a different copy.
source_base = sys.modules[SourceBase.__module__]


class Src(SourceBase):
    id = "test"


@pytest.fixture
def slept(monkeypatch):
    waits = []

    async def sleep(d):
        waits.append(d)
    monkeypatch.setattr(source_base.asyncio, "sleep", sleep)
    # Not the config of whatever machine runs the tests: with none installed,
    # default.json has player.type "none", which never waits.
    monkeypatch.setattr(source_base, "cfg", lambda *k, default=None: default)
    return waits


def test_waits_for_the_player_to_answer(slept):
    s = Src()
    s._player_get = AsyncMock(side_effect=[None, None, {"capabilities": ["spotify"]}])
    assert asyncio.run(s.player_capabilities()) == ["spotify"]
    assert len(slept) == 2


def test_an_answer_with_no_capabilities_is_final(slept):
    s = Src()
    s._player_get = AsyncMock(return_value={"capabilities": []})
    assert asyncio.run(s.player_capabilities()) == []
    assert slept == []


def test_gives_up_after_a_while(slept):
    s = Src()
    s._player_get = AsyncMock(return_value=None)
    assert asyncio.run(s.player_capabilities()) == []
    assert sum(slept) >= Src.PLAYER_WAIT and sum(slept) < Src.PLAYER_WAIT + 6


def test_no_wait_without_a_player_service(slept, monkeypatch):
    monkeypatch.setattr(source_base, "cfg",
                        lambda *k, default=None: "none" if k == ("player", "type") else default)
    s = Src()
    s._player_get = AsyncMock(return_value=None)
    assert asyncio.run(s.player_capabilities()) == []
    assert slept == []
