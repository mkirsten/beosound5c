"""Plex plays the track's own file, not an HLS transcode (issue #38).

track.getStreamURL() returns .../transcode/universal/start.m3u8, which
Sonos rejects with UPnP Error 800. fetch.py now stores the direct file URL
(.../library/parts/...), and drops caches that still hold transcode URLs.
"""
import importlib.util
from pathlib import Path
from types import SimpleNamespace

# fetch.py runs as a script and is never imported as sources.plex.fetch;
# importing it under that name would collide with sources.spotify.fetch
# (test_cross_source_import), so load it under a name of its own.
_PATH = Path(__file__).resolve().parents[3] / "services/sources/plex/fetch.py"
_spec = importlib.util.spec_from_file_location("plex_fetch_under_test", _PATH)
plex_fetch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plex_fetch)

cache_has_stale_urls = plex_fetch.cache_has_stale_urls
direct_stream_url = plex_fetch.direct_stream_url
fetch_playlist_tracks = plex_fetch.fetch_playlist_tracks

TOKEN = "tok123"
BASE = "https://10-0-0-5.abc.plex.direct:32400"


class FakeServer:
    def url(self, key, includeToken=False):
        return f"{BASE}{key}" + (f"?X-Plex-Token={TOKEN}" if includeToken else "")


def track(key="/library/parts/42/1700000000/file.flac", media=True):
    parts = [SimpleNamespace(key=key)]
    t = SimpleNamespace(
        title="Song", grandparentTitle="Artist", parentTitle="Album",
        thumbUrl=None, ratingKey=7, duration=1000, key="/library/metadata/7",
        media=[SimpleNamespace(parts=parts)] if media else [])

    def hls():
        raise AssertionError("getStreamURL gives an HLS playlist Sonos can't play")
    t.getStreamURL = hls
    return t


def test_direct_url_is_the_file_with_token():
    url = direct_stream_url(track(), FakeServer())
    assert url == f"{BASE}/library/parts/42/1700000000/file.flac?X-Plex-Token={TOKEN}"
    assert "transcode" not in url and ".m3u8" not in url


def test_track_without_media_has_no_url():
    assert direct_stream_url(track(media=False), FakeServer()) is None


def test_playlist_tracks_use_the_direct_url():
    playlist = SimpleNamespace(items=lambda: [track()])
    tracks = fetch_playlist_tracks(playlist, FakeServer())
    assert len(tracks) == 1
    assert "/library/parts/42/" in tracks[0]["url"]


def _cache(*urls):
    return {"p1": {"tracks": [{"url": u} for u in urls]}}


def test_cache_with_transcode_urls_is_dropped():
    old = f"{BASE}/audio/:/transcode/universal/start.m3u8?X-Plex-Token={TOKEN}"
    assert cache_has_stale_urls(_cache(old), TOKEN)


def test_cache_with_old_token_is_dropped():
    assert cache_has_stale_urls(_cache(f"{BASE}/library/parts/1/f.flac?X-Plex-Token=old"), TOKEN)


def test_any_stale_url_drops_the_cache():
    good = f"{BASE}/library/parts/1/f.flac?X-Plex-Token={TOKEN}"
    old = f"{BASE}/audio/:/transcode/universal/start.m3u8?X-Plex-Token={TOKEN}"
    assert cache_has_stale_urls(_cache(good, old), TOKEN)


def test_current_direct_urls_are_kept():
    good = f"{BASE}/library/parts/1/f.flac?X-Plex-Token={TOKEN}"
    assert not cache_has_stale_urls(_cache(good, ""), TOKEN)
    assert not cache_has_stale_urls({}, TOKEN)
