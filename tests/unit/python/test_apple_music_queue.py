"""Apple Music on Sonos: a playlist plays as a playlist (issue #28).

Picking a track, or any playlist you made yourself (library playlists have
no catalog link), used to send Sonos one song URL. The queue then held a
single track: next/prev did nothing and playback stopped after it. Now the
whole playlist is queued, starting at the chosen track.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from test_sonos_external_start import _install_fake_soco

SONG = "https://music.apple.com/se/song/clocks/1122776156"


def _song(n, url=True):
    return {"name": f"Song {n}", "artist": "A", "image": "",
            "url": f"https://music.apple.com/se/song/s{n}/{1000 + n}" if url else None}


def _service(playlist):
    from sources.apple_music.service import AppleMusicService
    svc = SimpleNamespace(
        playlists=[playlist],
        player_play=AsyncMock(return_value=True),
        post_media_update=AsyncMock(),
        _now_playing=AsyncMock(),
        _revert_failed_play=AsyncMock(),
    )
    play = AppleMusicService._play_playlist.__get__(svc)
    return svc, play


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


LIBRARY = {"id": "p.lib", "url": None, "tracks": [
    _song(0), _song(1, url=False), _song(2),
    # library-only song: fetch.py falls back to the library ID
    {"name": "Mine", "artist": "A", "url": "https://music.apple.com/se/song/mine/i.AbC123"},
]}
CATALOG = {"id": "pl.cat", "url": "https://music.apple.com/se/playlist/x/pl.cat",
           "tracks": [_song(0), _song(1)]}


def test_picked_track_queues_whole_playlist_from_that_track():
    svc, play = _service(LIBRARY)
    _run(play("p.lib", 2))
    kw = svc.player_play.await_args.kwargs
    assert kw["track_uris"] == [_song(0)["url"], _song(2)["url"]]
    assert kw["track_uri"] == _song(2)["url"]
    svc._now_playing.assert_awaited_once()


def test_library_playlist_without_track_queues_all_tracks():
    svc, play = _service(LIBRARY)
    _run(play("p.lib"))
    kw = svc.player_play.await_args.kwargs
    assert kw["track_uris"] == [_song(0)["url"], _song(2)["url"]]
    assert kw["track_uri"] == _song(0)["url"]


def test_picked_song_not_in_catalog_starts_at_next_playable():
    svc, play = _service(LIBRARY)
    _run(play("p.lib", 1))
    assert svc.player_play.await_args.kwargs["track_uri"] == _song(2)["url"]


def test_catalog_playlist_without_track_plays_the_link():
    svc, play = _service(CATALOG)
    _run(play("pl.cat"))
    assert svc.player_play.await_args.kwargs == {"uri": CATALOG["url"]}


def test_catalog_playlist_with_picked_track_queues_tracks():
    svc, play = _service(CATALOG)
    _run(play("pl.cat", 1))
    kw = svc.player_play.await_args.kwargs
    assert kw["track_uris"] == [_song(0)["url"], _song(1)["url"]]
    assert kw["track_uri"] == _song(1)["url"]


def test_playlist_of_only_library_songs_plays_nothing():
    svc, play = _service({"id": "p.x", "url": None, "tracks": [
        {"name": "Mine", "url": "https://music.apple.com/se/song/mine/i.AbC123"}]})
    _run(play("p.x", 0))
    svc.player_play.assert_not_awaited()


# A player that announces ``apple_music_library`` (the local player's
# MusicKit backend) is signed in as the owner and plays library-only songs.

def _library_player(playlist):
    svc, play = _service(playlist)
    svc._plays_library_songs = True
    return svc, play


MINE = "https://music.apple.com/se/song/mine/i.AbC123"


def test_library_song_is_queued_for_a_player_that_can_play_it():
    svc, play = _library_player(LIBRARY)
    _run(play("p.lib"))
    kw = svc.player_play.await_args.kwargs
    assert kw["track_uris"] == [_song(0)["url"], _song(2)["url"], MINE]


def test_picked_library_song_plays_itself_not_the_next_one():
    svc, play = _library_player(LIBRARY)
    _run(play("p.lib", 3))
    assert svc.player_play.await_args.kwargs["track_uri"] == MINE


def test_playlist_of_only_library_songs_plays_on_such_a_player():
    svc, play = _library_player({"id": "p.x", "url": None, "tracks": [
        {"name": "Mine", "url": MINE}]})
    _run(play("p.x", 0))
    assert svc.player_play.await_args.kwargs["track_uris"] == [MINE]


def test_a_song_with_no_link_at_all_is_still_skipped():
    svc, play = _library_player(LIBRARY)
    _run(play("p.lib", 1))
    assert svc.player_play.await_args.kwargs["track_uri"] == _song(2)["url"]


def test_failed_play_reverts():
    svc, play = _service(LIBRARY)
    svc.player_play.return_value = False
    _run(play("p.lib", 0))
    svc._revert_failed_play.assert_awaited_once()
    svc._now_playing.assert_not_awaited()


# ── Sonos side: share links must reach the queue untouched ──

@pytest.fixture
def sonos():
    _install_fake_soco()
    import players.sonos as sonos
    return sonos


def test_share_url(sonos):
    assert sonos.share_url("spotify:track:abc") == "https://open.spotify.com/track/abc"
    # Used to become "https///music.apple.com/..." (":" -> "/")
    assert sonos.share_url(SONG) == SONG


def test_track_key(sonos):
    assert sonos.track_key("spotify:track:abc") == "abc"
    assert sonos.track_key(SONG) == "1122776156"
    assert sonos.track_key("https://tidal.com/browse/track/77?u") == "77"
    # fetch.py's slug keeps "?" from the song name
    assert sonos.track_key("https://music.apple.com/se/song/why?/123") == "123"


def test_sonos_queues_apple_music_track_list(sonos, monkeypatch):
    queued = []

    class FakeShareLink:
        def __init__(self, coordinator): pass

        def add_share_link_to_queue(self, url):
            queued.append(url)

    monkeypatch.setattr(sonos, "ShareLinkPlugin", FakeShareLink)
    p = sonos.MediaServer()
    coordinator = MagicMock()
    p.sonos_viewer = MagicMock()
    p.sonos_viewer.get_coordinator.return_value = coordinator
    urls = [_song(n)["url"] for n in range(3)]

    async def go():
        ok = await p.play(uri=urls[1], track_uri=urls[1], track_uris=urls)
        await p._queue_backfill_task
        return ok

    assert _run(go())
    assert queued == [urls[1], urls[2], urls[0]]
    coordinator.play_from_queue.assert_called_once_with(0)
    assert p._suppress.expected_track == "1001"
