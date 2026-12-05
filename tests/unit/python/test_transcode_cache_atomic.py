"""TranscodeCache never serves a half-written or failed transcode.

ffmpeg used to write straight to the cached path, and get_or_transcode()
returns any file that exists there. A second request during a transcode
(or the prefetch of the next track) then got a truncated file and the
player skipped to the next track after a few seconds.
"""
import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "services"))

from lib.file_playback import transcode_cache as tc  # noqa: E402


class _FakeProc:
    def __init__(self, out_path, release, returncode):
        self._out = Path(out_path)
        self._release = release
        self.returncode = None
        self._rc = returncode

    async def communicate(self):
        self._out.write_bytes(b"half")          # partial output first
        await self._release.wait()
        if self._rc == 0:
            with self._out.open("ab") as f:
                f.write(b"-done")
        self.returncode = self._rc
        return b"", b"boom" if self._rc else b""


def _cache(tmp_path, monkeypatch, release, returncode=0):
    cache = tc.TranscodeCache(target_format="flac")
    cache._cache_dir = tmp_path
    calls = []

    async def fake_exec(*args, **kwargs):
        calls.append(args)
        return _FakeProc(args[-1], release, returncode)

    monkeypatch.setattr(tc.asyncio, "create_subprocess_exec", fake_exec)
    return cache, calls


@pytest.mark.asyncio
async def test_partial_output_is_not_served(tmp_path, monkeypatch):
    release = asyncio.Event()
    cache, calls = _cache(tmp_path, monkeypatch, release)
    first = asyncio.create_task(cache.get_or_transcode("/music/a.wma"))
    await asyncio.sleep(0.01)                  # ffmpeg has written "half"
    final = cache._cached_path("/music/a.wma")
    assert not final.exists(), "half-written output visible at the cached path"

    second = asyncio.create_task(cache.get_or_transcode("/music/a.wma"))
    await asyncio.sleep(0.01)
    assert not second.done(), "second request must wait for the transcode"

    release.set()
    p1, p2 = await first, await second
    assert p1 == p2 == str(final)
    assert final.read_bytes() == b"half-done"
    assert len(calls) == 1
    assert calls[0][calls[0].index("-f") + 1] == "flac"


@pytest.mark.asyncio
async def test_failed_transcode_leaves_nothing(tmp_path, monkeypatch):
    release = asyncio.Event()
    release.set()
    cache, _ = _cache(tmp_path, monkeypatch, release, returncode=1)
    assert await cache.get_or_transcode("/music/b.wma") is None
    assert list(tmp_path.iterdir()) == []
