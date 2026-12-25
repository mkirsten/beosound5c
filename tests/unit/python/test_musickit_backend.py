"""Tests for Apple Music on the local player (lib/musickit.py).

The browser itself is not started here. What is tested is everything around
it: turning Apple Music links into a queue, the playback clock kept from the
host page's reports, who may talk to the host endpoints, and that the local
player silences the right backend when another one takes over.
"""

from __future__ import annotations

import asyncio
import time

import pytest
from aiohttp import web

from lib import musickit
from lib.musickit import MusicKitBackend, build_queue, parse_url

SONG_A = "https://music.apple.com/se/song/never-let-me-go/1442959208"
SONG_B = "https://music.apple.com/se/song/when-i-fall-in-love/1442959604"
SONG_C = "https://music.apple.com/se/song/higher/1720391913"


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# ── links ────────────────────────────────────────────────────────────────

class TestParseUrl:
    @pytest.mark.parametrize("url,expected", [
        (SONG_A, {"storefront": "se", "kind": "song", "id": "1442959208"}),
        # no slug
        ("https://music.apple.com/us/song/203709340",
         {"storefront": "us", "kind": "song", "id": "203709340"}),
        # an album link that points at one of its songs
        ("https://music.apple.com/se/album/when-i-fall-in-love/1442958910?i=1442959604",
         {"storefront": "se", "kind": "song", "id": "1442959604"}),
        ("https://music.apple.com/se/album/purpose/1440825845",
         {"storefront": "se", "kind": "album", "id": "1440825845"}),
        ("https://music.apple.com/se/playlist/60s-music/pl.u-abc123DEF",
         {"storefront": "se", "kind": "playlist", "id": "pl.u-abc123DEF"}),
        ("http://music.apple.com/gb/song/x/42",
         {"storefront": "gb", "kind": "song", "id": "42"}),
        # a song that is only in the owner's library, not in the catalogue
        ("https://music.apple.com/se/song/jesu,-joy-of-man's-desiring--(js-bach)/i.eoD8JB9fk0xLXJ",
         {"storefront": "se", "kind": "song", "id": "i.eoD8JB9fk0xLXJ"}),
        ("https://music.apple.com/se/song/små-lätta-moln/i.GEG7ANxTPKep69",
         {"storefront": "se", "kind": "song", "id": "i.GEG7ANxTPKep69"}),
    ])
    def test_apple_music_links(self, url, expected):
        assert parse_url(url) == expected

    @pytest.mark.parametrize("url", [
        "", None,
        "https://open.spotify.com/track/0NpZenGEA81m99MX1Q677C",
        "https://tidal.com/browse/track/1234",
        "https://music.apple.com/se/artist/dinah-washington/97251",
        "https://example.com/music.apple.com/se/song/x/1",
    ])
    def test_everything_else_is_refused(self, url):
        assert parse_url(url) is None


class TestBuildQueue:
    def test_track_list_starts_at_the_chosen_track(self):
        q = build_queue(SONG_B, SONG_B, [SONG_A, SONG_B, SONG_C])
        assert q == {"songs": ["1442959208", "1442959604", "1720391913"], "start": 1}

    def test_start_counts_only_tracks_that_made_it_into_the_queue(self):
        # A link that is not a song is dropped, so the chosen track's index
        # in the queue is not its index in the list that was sent.
        other = "https://open.spotify.com/track/abc"
        q = build_queue(SONG_C, SONG_C, [SONG_A, other, SONG_C])
        assert q == {"songs": ["1442959208", "1720391913"], "start": 1}

    def test_catalogue_and_library_songs_share_a_queue(self):
        mine = "https://music.apple.com/se/song/the-chess-game/i.mmpYr0ehlRv0X4"
        q = build_queue(mine, mine, [SONG_A, mine, SONG_C])
        assert q == {"songs": ["1442959208", "i.mmpYr0ehlRv0X4", "1720391913"],
                     "start": 1}

    def test_single_song(self):
        assert build_queue(SONG_A) == {"songs": ["1442959208"], "start": 0}

    def test_playlist_and_album_play_as_containers(self):
        assert build_queue("https://music.apple.com/se/playlist/x/pl.abc") == \
            {"playlist": "pl.abc", "start": 0}
        assert build_queue("https://music.apple.com/se/album/x/99") == \
            {"album": "99", "start": 0}

    def test_list_without_any_song_falls_back_to_the_link(self):
        q = build_queue(SONG_A, None, ["https://open.spotify.com/track/abc"])
        assert q == {"songs": ["1442959208"], "start": 0}

    def test_not_apple_music(self):
        assert build_queue("https://tidal.com/browse/track/1") is None


# ── availability ─────────────────────────────────────────────────────────

class TestUnavailableReason:
    def _have(self, monkeypatch, tmp_path, *, chromium=True, cdm=True):
        present = {"chromium": chromium, "chromium-browser": False}
        monkeypatch.setattr(musickit.shutil, "which",
                            lambda name: f"/usr/bin/{name}" if present.get(name) else None)
        if cdm:
            (tmp_path / "manifest.json").write_text("{}")
        monkeypatch.setattr(musickit, "WIDEVINE_DIR", str(tmp_path))

    def test_all_present(self, monkeypatch, tmp_path):
        self._have(monkeypatch, tmp_path)
        assert musickit.unavailable_reason() is None

    def test_names_what_is_missing(self, monkeypatch, tmp_path):
        self._have(monkeypatch, tmp_path, chromium=False)
        assert "chromium" in musickit.unavailable_reason()

    def test_missing_widevine(self, monkeypatch, tmp_path):
        self._have(monkeypatch, tmp_path, cdm=False)
        assert "libwidevinecdm0" in musickit.unavailable_reason()


def test_profile_carries_the_widevine_hint(monkeypatch, tmp_path):
    """Chromium only registers a system Widevine through this file."""
    import json
    profile = tmp_path / "profile"
    monkeypatch.setattr(musickit, "PROFILE_DIR", str(profile))
    musickit._prepare_profile()
    hint = profile / "WidevineCdm" / "latest-component-updated-widevine-cdm"
    assert json.loads(hint.read_text()) == {"Path": musickit.WIDEVINE_DIR}


# ── the backend, without a browser ───────────────────────────────────────

def _backend(events=None):
    async def on_event(kind, data):
        if events is not None:
            events.append((kind, data))
    return MusicKitBackend(8766, lambda: {}, on_event)


class TestPlaybackClock:
    def test_runs_while_playing_and_stops_when_paused(self, monkeypatch):
        now = [1000.0]
        monkeypatch.setattr(time, "monotonic", lambda: now[0])
        b = _backend()

        async def scenario():
            await b._on_message({"type": "track", "duration_ms": 200_000})
            await b._on_message({"type": "state", "state": "playing"})
            await b._on_message({"type": "time", "position_ms": 10_000,
                                 "duration_ms": 200_000})
            now[0] += 3
            assert b.position() == (13_000, 200_000)

            await b._on_message({"type": "state", "state": "paused"})
            now[0] += 60
            assert b.position() == (13_000, 200_000)   # frozen

            await b._on_message({"type": "state", "state": "playing"})
            now[0] += 2
            assert b.position() == (15_000, 200_000)   # carries on from there
        run(scenario())

    def test_never_runs_past_the_end(self, monkeypatch):
        now = [0.0]
        monkeypatch.setattr(time, "monotonic", lambda: now[0])
        b = _backend()

        async def scenario():
            await b._on_message({"type": "state", "state": "playing"})
            await b._on_message({"type": "time", "position_ms": 9_000,
                                 "duration_ms": 10_000})
            now[0] += 30
            assert b.position() == (10_000, 10_000)
        run(scenario())

    def test_nothing_to_report_before_a_track(self):
        assert _backend().position() is None


def test_events_reach_the_player():
    events = []
    b = _backend(events)

    async def scenario():
        await b._on_message({"type": "track", "title": "Higher", "duration_ms": 1})
        await b._on_message({"type": "state", "state": "playing"})
        await b._on_message({"type": "error", "message": "x", "code": "DEVICE_LIMIT"})
    run(scenario())
    assert [k for k, _ in events] == ["track", "state", "error"]
    assert b.track["title"] == "Higher" and b.state == "playing"


def test_session_changes_are_noticed():
    """A reconnected account must make the host page load again."""
    a = {"developer_token": "d", "user_token": "u1", "storefront": "se"}
    b = dict(a, user_token="u2")
    assert MusicKitBackend._key(a) == MusicKitBackend._key(dict(a))
    assert MusicKitBackend._key(a) != MusicKitBackend._key(b)


def test_commands_fail_cleanly_without_a_browser():
    b = _backend()

    async def scenario():
        assert await b.pause() is False
        assert await b.next_track() is False
        # Stopping what is not running is not a failure.
        assert await b.stop_playback() is True
    run(scenario())


class _Req:
    def __init__(self, remote):
        self.remote = remote


class TestLocalOnly:
    """The session holds the Music User Token: this machine only."""

    @pytest.mark.parametrize("remote", ["127.0.0.1", "::1"])
    def test_loopback_allowed(self, remote):
        MusicKitBackend._local_only(_Req(remote))

    @pytest.mark.parametrize("remote", ["10.0.11.8", "192.168.1.20", None])
    def test_the_network_is_refused(self, remote):
        with pytest.raises(web.HTTPForbidden):
            MusicKitBackend._local_only(_Req(remote))


# ── the local player's dispatch ──────────────────────────────────────────

class _FakeMusicKit:
    def __init__(self, ok=True, can_prepare=True, player=None):
        self.ok, self.can_prepare, self.player = ok, can_prepare, player
        self.calls, self.track = [], {"url": SONG_A}
        self.backend_during_play = "not called"

    async def prepare(self):
        return self.can_prepare

    async def play(self, queue):
        self.calls.append(("play", queue))
        if self.player is not None:
            self.backend_during_play = self.player._active_backend
        return self.ok

    async def stop_playback(self):
        self.calls.append(("stop",))
        return True

    async def pause(self):
        self.calls.append(("pause",))
        return True

    def position(self):
        return (1, 2)


class _FakeLibrespot:
    connected = True

    def __init__(self):
        self.calls = []

    async def play(self, uri, skip_to_uri=None):
        self.calls.append(("play", uri))
        return True

    async def pause(self):
        self.calls.append(("pause",))
        return True


@pytest.fixture
def player(monkeypatch):
    from players import local
    monkeypatch.setattr(local, "unavailable_reason", lambda: None)
    p = local.LocalPlayer()
    p._musickit = _FakeMusicKit()
    p._librespot = _FakeLibrespot()

    async def _no_mpv():
        return None
    p._kill_mpv = _no_mpv
    return p


class TestLocalPlayerDispatch:
    def test_apple_music_link_goes_to_musickit(self, player):
        ok = run(player.play(uri=SONG_B, track_uri=SONG_B,
                             track_uris=[SONG_A, SONG_B]))
        assert ok is True
        assert player._musickit.calls == [
            ("play", {"songs": ["1442959208", "1442959604"], "start": 1})]
        assert player._active_backend == "musickit"
        assert run(player.get_track_uri()) == SONG_A
        assert run(player.get_position()) == (1, 2)

    def test_starting_apple_music_pauses_spotify(self, player):
        player._active_backend = "librespot"
        run(player.play(uri=SONG_A))
        assert ("pause",) in player._librespot.calls

    def test_starting_spotify_stops_apple_music(self, player):
        run(player.play(uri=SONG_A))
        run(player.play(uri="spotify:playlist:37i9dQZF1DXcBWIGoYBM5M"))
        assert ("stop",) in player._musickit.calls
        assert player._active_backend == "librespot"

    def test_a_start_that_cannot_work_leaves_the_music_alone(self, player):
        """Not logged in, no Widevine, browser will not start: Spotify plays on."""
        player._musickit = _FakeMusicKit(can_prepare=False)
        player._active_backend = "librespot"
        player._current_playback_state = "playing"
        assert run(player.play(uri=SONG_A)) is False
        assert player._active_backend == "librespot"
        assert player._current_playback_state == "playing"
        assert player._librespot.calls == []      # never paused
        assert player._musickit.calls == []

    def test_a_queue_that_fails_is_reported_as_silence(self, player):
        """By then Spotify has been paused, so 'stopped' is the truth."""
        player._musickit = _FakeMusicKit(ok=False)
        player._active_backend = "librespot"
        assert run(player.play(uri=SONG_A)) is False
        assert (player._active_backend, player._current_playback_state) == (None, "stopped")

    def test_audio_is_claimed_before_play_so_the_first_track_is_not_dropped(self, player):
        """MusicKit announces the first track while play() is still awaited.

        Events from a backend that is not the active one are ignored, so the
        backend has to be the active one already. Claimed after play(), the
        first track showed a running clock and no title, artist or artwork.
        """
        player._musickit = _FakeMusicKit(player=player)
        player._active_backend = "librespot"
        run(player.play(uri=SONG_A))
        assert player._musickit.backend_during_play == "musickit"

    def test_first_track_event_is_broadcast(self, player):
        sent = []

        async def broadcast(media, reason="update"):
            sent.append((media, reason))

        async def no_artwork(url):
            return None
        player.broadcast_media_update = broadcast
        player.fetch_artwork = no_artwork
        player._active_backend = "musickit"
        run(player._on_musickit_event("track", {
            "title": "Higher", "artist": "Michael Bublé", "album": "Higher",
            "artwork": "https://example.invalid/a.jpg", "duration_ms": 181000}))
        media, reason = sent[0]
        assert reason == "track_change"
        assert (media["title"], media["artist"], media["duration"]) == \
            ("Higher", "Michael Bublé", 181000)

    def test_without_widevine_it_says_why(self, player, monkeypatch, caplog):
        from players import local
        monkeypatch.setattr(local, "unavailable_reason",
                            lambda: "the Widevine CDM is not installed")
        with caplog.at_level("WARNING"):
            assert run(player.play(uri=SONG_A)) is False
        assert "Widevine" in caplog.text
        assert player._musickit.calls == []

    def test_capability_follows_availability(self, player, monkeypatch):
        from players import local
        caps = run(player.get_capabilities())
        assert "apple_music" in caps and "apple_music_library" in caps
        monkeypatch.setattr(local, "unavailable_reason", lambda: "no Widevine")
        caps = run(player.get_capabilities())
        assert "apple_music" not in caps and "apple_music_library" not in caps

    def _announce(self, player, monkeypatch, before, then):
        """Run the announce step against a router that reports ``then``."""
        from players import local
        monkeypatch.setattr(local, "SOURCE_SWITCH_POLL", 0.001)
        monkeypatch.setattr(local, "SOURCE_SWITCH_WAIT", 0.05)
        answers = iter(then)
        last = [then[-1]]

        async def active():
            return next(answers, last[0])
        player._router_active_source = active
        sent = []

        async def on_event(kind, data):
            sent.append((kind, data))
        player._on_musickit_event = on_event
        player._active_backend = "musickit"
        player._musickit.track = {"title": "Never Let Me Go"}
        run(player._announce_after_source_switch(before))
        return sent

    def test_first_track_is_repeated_once_the_source_has_switched(self, player, monkeypatch):
        """The router clears the old source's metadata as it switches, and
        MusicKit announced the first track before that: a running clock and
        no title. So it is said again, after the switch is seen to happen."""
        sent = self._announce(player, monkeypatch, "spotify",
                              ["spotify", "spotify", "apple_music"])
        assert sent == [("track", {"title": "Never Let Me Go"})]

    def test_the_gap_between_sources_is_not_taken_for_the_switch(self, player, monkeypatch):
        """While the old source stops there is no active source at all.
        Repeating the track then would put it ahead of the switch again."""
        sent = self._announce(player, monkeypatch, "spotify", ["", "", "apple_music"])
        assert len(sent) == 1

    def test_nothing_is_repeated_when_the_source_did_not_change(self, player, monkeypatch):
        sent = self._announce(player, monkeypatch, "apple_music", ["apple_music"])
        assert sent == []

    def test_nothing_is_repeated_if_the_router_stays_silent(self, player, monkeypatch):
        sent = self._announce(player, monkeypatch, "spotify", [None])
        assert sent == []

    def test_spotify_started_from_a_phone_stops_apple_music(self, player):
        """go-librespot reports 'playing' by itself when someone picks the
        BeoSound in the Spotify app. Two programmes must not mix."""
        player._active_backend = "musickit"
        player._current_playback_state = "playing"
        run(player._on_librespot_event("playing", {}))
        assert ("stop",) in player._musickit.calls
        assert player._active_backend == "librespot"

    def test_librespot_going_quiet_does_not_stop_apple_music(self, player):
        """It was paused to make way; its own state says nothing about the audio."""
        player._active_backend = "musickit"
        player._current_playback_state = "playing"
        for event in ("paused", "stopped", "inactive"):
            run(player._on_librespot_event(event, {}))
        assert (player._active_backend, player._current_playback_state) == ("musickit", "playing")

    def test_late_events_from_a_stopped_backend_are_ignored(self, player):
        player._active_backend = "librespot"
        player._current_playback_state = "playing"
        run(player._on_musickit_event("state", {"state": "stopped"}))
        assert player._current_playback_state == "playing"

    def test_browser_dying_stops_apple_music_only(self, player):
        player._active_backend = "musickit"
        player._current_playback_state = "playing"
        run(player._on_musickit_event("gone", {"was_playing": True}))
        assert (player._active_backend, player._current_playback_state) == (None, "stopped")

        player._active_backend = "librespot"
        player._current_playback_state = "playing"
        run(player._on_musickit_event("gone", {"was_playing": False}))
        assert player._active_backend == "librespot"
