"""Stream resolution for music videos: which player client, and is it playable.

YouTube keeps changing which of its own apps it hands a progressive stream
to. The resolver therefore asks as several, fetches each answer the way the
browser will, and remembers the one that worked. These tests pin that down
without running yt-dlp or touching the network.
"""

from __future__ import annotations

import asyncio
import subprocess
from types import SimpleNamespace

import pytest

from lib import music_video
from lib.music_video import MusicVideoClient, PLAYER_CLIENTS, _ytdlp_stream_url


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _resolver(monkeypatch, answers, playable):
    """A client whose yt-dlp and probe are scripted.

    answers:  player client -> URL, or None for "no stream"
    playable: set of URLs the browser could fetch
    """
    asked = []

    def fake_ytdlp(video_id, client):
        asked.append(client)
        return answers.get(client), True
    monkeypatch.setattr(music_video, "_ytdlp_stream_url", fake_ytdlp)

    c = MusicVideoClient()

    async def fake_playable(url, session):
        return url in playable
    c._playable = fake_playable
    return c, asked


def test_first_client_that_plays_wins(monkeypatch):
    c, asked = _resolver(monkeypatch, {"tv_simply": "https://v/ok"}, {"https://v/ok"})
    assert run(c._resolve_stream("vid", None)) == "https://v/ok"
    assert asked == ["tv_simply"]


def test_a_client_with_no_stream_is_passed_over(monkeypatch):
    """What 'android' does since YouTube stopped giving it formats."""
    c, asked = _resolver(monkeypatch,
                         {"tv_simply": None, "android": "https://v/a"},
                         {"https://v/a"})
    assert run(c._resolve_stream("vid", None)) == "https://v/a"
    assert asked == ["tv_simply", "android"]


def test_a_url_the_browser_cannot_fetch_is_not_returned(monkeypatch):
    """yt-dlp's default client resolves fine — to a URL that answers 403."""
    c, asked = _resolver(monkeypatch,
                         {"tv_simply": "https://v/403", "android": None,
                          "": "https://v/ok"},
                         {"https://v/ok"})
    assert run(c._resolve_stream("vid", None)) == "https://v/ok"
    assert asked == list(PLAYER_CLIENTS)


def test_nothing_playable_gives_none_and_says_why(monkeypatch, caplog):
    c, _ = _resolver(monkeypatch, {"tv_simply": "https://v/403"}, set())
    with caplog.at_level("INFO", logger="music-video"):
        assert run(c._resolve_stream("vid", None)) is None
    assert "tv_simply: not fetchable" in caplog.text
    assert "android: no stream" in caplog.text


def test_the_client_that_worked_is_asked_first_next_time(monkeypatch):
    c, asked = _resolver(monkeypatch, {"android": "https://v/a"}, {"https://v/a"})
    run(c._resolve_stream("one", None))
    assert asked == ["tv_simply", "android"]
    del asked[:]
    run(c._resolve_stream("two", None))
    assert asked == ["android"]                 # straight to the one that works
    assert sorted(c._clients) == sorted(PLAYER_CLIENTS)   # none forgotten


def test_missing_ytdlp_is_reported_as_missing(monkeypatch, caplog):
    """It used to be logged with the same words as 'YouTube said no'."""
    monkeypatch.setattr(music_video, "_ytdlp_stream_url",
                        lambda video_id, client: (None, False))
    c = MusicVideoClient()
    with caplog.at_level("WARNING", logger="music-video"):
        assert run(c._resolve_stream("vid", None)) is None
    assert "not installed" in caplog.text


# ── the probe ────────────────────────────────────────────────────────────

class _Resp:
    def __init__(self, status):
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Session:
    def __init__(self, status=None, error=None):
        self.status, self.error, self.requests = status, error, []

    def get(self, url, headers=None, timeout=None):
        self.requests.append((url, headers))
        if self.error:
            raise self.error
        return _Resp(self.status)


@pytest.mark.parametrize("status,expected", [
    (206, True), (200, True), (403, False), (404, False), (500, False)])
def test_playable_follows_the_status(status, expected):
    assert run(MusicVideoClient()._playable("https://v/x", _Session(status))) is expected


def test_probe_asks_the_way_a_video_element_does():
    session = _Session(206)
    run(MusicVideoClient()._playable("https://v/x", session))
    assert session.requests == [("https://v/x", {"Range": "bytes=0-"})]


def test_a_probe_that_cannot_connect_is_not_playable():
    session = _Session(error=OSError("unreachable"))
    assert run(MusicVideoClient()._playable("https://v/x", session)) is False


# ── the yt-dlp call ──────────────────────────────────────────────────────

def _fake_run(monkeypatch, outcome):
    calls = []

    def fake(cmd, **kw):
        calls.append(cmd)
        result = outcome(cmd)
        if isinstance(result, Exception):
            raise result
        return result
    monkeypatch.setattr(subprocess, "run", fake)
    return calls


def test_player_client_is_passed_to_ytdlp(monkeypatch):
    calls = _fake_run(monkeypatch, lambda cmd: SimpleNamespace(
        returncode=0, stdout="https://v/ok\n", stderr=""))
    assert _ytdlp_stream_url("vid", "tv_simply") == ("https://v/ok", True)
    cmd = calls[0]
    assert cmd[cmd.index("--extractor-args") + 1] == "youtube:player_client=tv_simply"
    assert cmd[-2:] == ["--", "vid"]


def test_default_client_passes_no_extractor_args(monkeypatch):
    calls = _fake_run(monkeypatch, lambda cmd: SimpleNamespace(
        returncode=0, stdout="https://v/ok\n", stderr=""))
    _ytdlp_stream_url("vid", "")
    assert "--extractor-args" not in calls[0]


def test_only_progressive_http_formats_are_asked_for(monkeypatch):
    """An HLS manifest resolves and fetches, and does not play from a src."""
    calls = _fake_run(monkeypatch, lambda cmd: SimpleNamespace(
        returncode=0, stdout="https://v/ok\n", stderr=""))
    _ytdlp_stream_url("vid", "")
    fmt = calls[0][calls[0].index("-f") + 1]
    assert all("protocol^=http" in alt for alt in fmt.split("/"))


def test_no_stream_is_not_the_same_as_no_ytdlp(monkeypatch):
    _fake_run(monkeypatch, lambda cmd: SimpleNamespace(
        returncode=1, stdout="", stderr="Requested format is not available"))
    assert _ytdlp_stream_url("vid", "android") == (None, True)

    _fake_run(monkeypatch, lambda cmd: FileNotFoundError())
    assert _ytdlp_stream_url("vid", "android") == (None, False)


def test_binary_is_looked_for_in_each_known_place(monkeypatch):
    def outcome(cmd):
        if cmd[0] == music_video._YTDLP_BINS[0]:
            return FileNotFoundError()
        return SimpleNamespace(returncode=0, stdout="https://v/ok\n", stderr="")
    calls = _fake_run(monkeypatch, outcome)
    assert _ytdlp_stream_url("vid", "") == ("https://v/ok", True)
    assert [c[0] for c in calls] == list(music_video._YTDLP_BINS[:2])


def test_a_refusal_is_not_put_to_an_older_copy(monkeypatch):
    calls = _fake_run(monkeypatch, lambda cmd: SimpleNamespace(
        returncode=1, stdout="", stderr="nope"))
    _ytdlp_stream_url("vid", "android")
    assert len(calls) == 1
