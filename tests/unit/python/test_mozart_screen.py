"""Mozart: an external start or skip must not leave PLAYING blank.

The router's playback override used to be spawned after the track broadcast,
with the default push_idle=True, so its idle media_update could land last
and wipe the title and artwork. It is now awaited first with push_idle=False,
as SonosPlayer does. Artwork that only arrives in a later metadata event for
the same track is fetched then, once per URL.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "services"))

import players.mozart as mozart_mod  # noqa: E402


def _player():
    p = mozart_mod.MozartPlayer()
    p.ip = "127.0.0.1"
    p.running = True
    calls = []

    async def override(**kw):
        calls.append(("override", kw))

    async def broadcast(media, reason):
        calls.append(("broadcast", reason, media.get("artwork")))

    p.notify_router_playback_override = override
    p.broadcast_media_update = broadcast
    p.trigger_wake = AsyncMock()
    p.fetch_artwork = AsyncMock(return_value=None)
    p.seconds_since_command = lambda: 999.0      # nothing pressed on the BS5c
    return p, calls


def _state(st="playing", title="Moondance", art=None):
    md = {"title": title, "artistName": "Van Morrison", "albumName": "Moondance"}
    if art:
        md["art"] = [{"url": art, "size": "large"}]
    return {"state": {"value": st}, "metadata": md}


def test_external_start_clears_the_source_before_broadcasting():
    p, calls = _player()
    asyncio.run(p._apply_state(_state()))
    kinds = [c[0] for c in calls]
    assert kinds == ["override", "broadcast"], calls
    assert calls[0][1] == {"force": True, "push_idle": False}


def test_external_skip_while_playing_clears_once_before_broadcasting():
    p, calls = _player()
    asyncio.run(p._apply_state(_state()))
    calls.clear()
    asyncio.run(p._apply_state(_state(title="Into the Mystic")))
    assert [c[0] for c in calls] == ["override", "broadcast"]
    assert calls[0][1]["push_idle"] is False


def test_a_start_from_the_bs5c_does_not_override():
    p, calls = _player()
    p.seconds_since_command = lambda: 0.5
    asyncio.run(p._apply_state(_state()))
    assert [c[0] for c in calls] == ["broadcast"]


def test_late_artwork_is_fetched_once_per_url():
    p, calls = _player()
    asyncio.run(p._apply_state(_state()))                       # no art yet
    assert p.fetch_artwork.await_count == 0
    asyncio.run(p._apply_state(_state(art="http://core/a.jpg")))
    assert p.fetch_artwork.await_count == 1
    # The fetch failed (returns None); progress events must not retry it.
    for _ in range(3):
        asyncio.run(p._apply_state(_state(art="http://core/a.jpg")))
    assert p.fetch_artwork.await_count == 1
    assert [c[1] for c in calls if c[0] == "broadcast"] == ["track_change", "track_change"]


def test_speakers_keep_being_looked_for_until_registered(monkeypatch):
    """A Core that wakes after the Pi used to leave SPEAKERS out for good
    after 10 tries, or after one failed router call."""
    p, _ = _player()
    peers = iter([{}] * 12 + [{"1.2.3.4": {}}] * 2)
    async def refresh():
        return next(peers)
    results = iter([False, True])          # first router call fails
    p._refresh_peers = refresh
    p.register_speakers_source = AsyncMock(side_effect=lambda *_: next(results))
    async def no_sleep(_s):
        pass
    monkeypatch.setattr(mozart_mod.asyncio, "sleep", no_sleep)
    asyncio.run(p._register_speakers_when_found())
    assert p._speakers_registered
    assert p.register_speakers_source.await_count == 2


def test_streaming_link_is_refused_not_resumed():
    """An Apple Music/Spotify link can't start on a Core; resuming instead
    restarted whatever played last (or 400 "No active source")."""
    p, _ = _player()
    p._cmd = AsyncMock(return_value=True)
    assert asyncio.run(p.play(uri="https://music.apple.com/se/song/x/1")) is False
    p._cmd.assert_not_called()
