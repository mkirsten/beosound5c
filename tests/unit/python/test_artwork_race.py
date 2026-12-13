"""Kitchen, Dec 2026: choosing a Christmas playlist right after another one
showed the previous track's cover for ~30 s.

The Sonos was busy queueing 150 tracks and took 18 s to serve artwork. The
monitor's media fetch for the old track (Whitney Houston) finished after the
new playlist had been chosen, and its update replaced the new playlist's
metadata on screen. The new track's own update then came without a cover,
since that fetch timed out too.
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

from lib.media_state import MediaState

from test_sonos_external_start import _install_fake_soco


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _player():
    _install_fake_soco()
    from players.sonos import MediaServer
    p = MediaServer()
    viewer = MagicMock()
    viewer.get_current_track_info.return_value = {
        "title": "I Will Always Love You", "artist": "Whitney Houston",
        "album": "The Bodyguard", "uri": "x-sonos-spotify:spotify%3atrack%3aOLD"}
    viewer.get_artwork_url.return_value = "http://sonos/getaa?old"
    viewer.get_coordinator.return_value = None
    viewer.sonos = None
    p.sonos_viewer = viewer
    p._spawn = MagicMock()
    return p


def test_media_fetch_dropped_when_a_command_arrives_meanwhile():
    p = _player()
    p._last_internal_command = time.monotonic() - 30

    async def slow_artwork(url):
        p._stamp_command()          # user picks a new playlist mid-fetch
        return {"base64": "AAAA", "size": (640, 640)}
    p.sonos_viewer.fetch_artwork_async = slow_artwork

    assert _run(p.fetch_media_data()) is None


def test_media_fetch_kept_when_nothing_happens_meanwhile():
    p = _player()
    p._last_internal_command = time.monotonic() - 30
    p.sonos_viewer.fetch_artwork_async = AsyncMock(
        return_value={"base64": "AAAA", "size": (640, 640)})

    data = _run(p.fetch_media_data())
    assert data["title"] == "I Will Always Love You"
    assert data["artwork"] == "data:image/jpeg;base64,AAAA"


# ── Router keeps a cover it already has ─────────────────────────────────────

def _accept(ms, payload):
    async def go():
        await ms.accept_and_push(payload, "track_change")
    _run(go())
    return ms.state


def _ms():
    ms = MediaState()
    ms.push_media = AsyncMock()
    return ms


def test_update_without_cover_keeps_the_cover_for_the_same_track():
    ms = _ms()
    _accept(ms, {"title": "Santa, Can’t You Hear Me", "artist": "Kelly Clarkson",
                 "artwork": "https://i.scdn.co/image/abc"})
    state = _accept(ms, {"title": "Santa, Can’t You Hear Me",
                         "artist": "Kelly Clarkson", "artwork": None,
                         "track_id": "2O3MQ6H3gjrIWDcpeTrikT"})
    assert state["artwork"] == "https://i.scdn.co/image/abc"


def test_update_without_cover_for_another_track_stays_blank():
    ms = _ms()
    _accept(ms, {"title": "I Will Always Love You", "artist": "Whitney Houston",
                 "artwork": "data:image/jpeg;base64,AAAA"})
    state = _accept(ms, {"title": "Santa, Can’t You Hear Me",
                         "artist": "Kelly Clarkson", "artwork": None})
    assert not state["artwork"]


def test_different_track_ids_never_share_a_cover():
    ms = _ms()
    _accept(ms, {"title": "Silent Night", "artist": "Choir",
                 "track_id": "aaa", "artwork": "x"})
    state = _accept(ms, {"title": "Silent Night", "artist": "Choir",
                         "track_id": "bbb", "artwork": ""})
    assert not state["artwork"]
