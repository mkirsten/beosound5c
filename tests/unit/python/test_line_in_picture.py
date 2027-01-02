"""The owner's picture for Sonos Line-in: storing it and showing it."""

import asyncio
import base64
import os
import sys
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

Image = pytest.importorskip("PIL.Image")

# hid is hardware; input.py imports it at the top
sys.modules.setdefault("hid", MagicMock())
import input as beo_input  # noqa: E402  (services/input.py)
from lib import line_in_picture  # noqa: E402
from test_sonos_external_start import _install_fake_soco  # noqa: E402

LINE_IN = "x-rincon-stream:RINCON_949F3EC1234501400"
URL = "/config/line-in-picture"


@pytest.fixture(autouse=True)
def config_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("BS5C_CONFIG_DIR", str(tmp_path))
    return tmp_path


def _png(size=(1600, 800), mode="RGBA"):
    buf = BytesIO()
    Image.new(mode, size, "red").save(buf, "PNG")
    return buf.getvalue()


def _with_client(use):
    async def go():
        app = web.Application()
        app.router.add_get(URL, beo_input.handle_line_in_picture)
        app.router.add_post(URL, beo_input.handle_line_in_picture)
        async with TestClient(TestServer(app)) as client:
            return await use(client)
    return asyncio.run(go())


def test_upload_show_and_remove(config_dir):
    async def use(c):
        assert (await c.get(URL)).status == 404
        assert (await c.post(URL, data=_png())).status == 200
        r = await c.get(URL)
        assert Image.open(BytesIO(await r.read())).size == (1000, 500)
        assert os.listdir(config_dir) == ["line_in_picture.jpg"]
        assert (await c.post(URL)).status == 200
        assert (await c.get(URL)).status == 404
        assert (await c.post(URL)).status == 200   # nothing to remove is fine
    _with_client(use)


def test_what_is_not_a_picture_keeps_the_old_one():
    line_in_picture.save(_png())
    before = line_in_picture.load()

    async def use(c):
        assert (await c.post(URL, data=b"hello")).status == 400
    _with_client(use)
    assert line_in_picture.load() == before


def test_other_sites_are_refused():
    async def use(c):
        r = await c.post(URL, data=_png(), headers={"Origin": "https://evil.example"})
        assert r.status == 403
    _with_client(use)
    assert line_in_picture.load() is None


def _media(uri, album_art=""):
    _install_fake_soco()
    from players.sonos import MediaServer
    p = MediaServer()
    viewer = p.sonos_viewer = MagicMock()
    viewer.get_current_track_info.return_value = {"uri": uri, "title": "Line-In"}
    viewer.get_artwork_url.return_value = album_art
    viewer.fetch_artwork_async = AsyncMock(return_value={"base64": "COVER", "size": (1, 1)})
    return asyncio.run(p.fetch_media_data())


def test_line_in_shows_the_picture():
    line_in_picture.save(_png())
    artwork = _media(LINE_IN)["artwork"]
    data = base64.b64decode(artwork.removeprefix("data:image/jpeg;base64,"))
    assert Image.open(BytesIO(data)).size == (1000, 500)


def test_line_in_without_a_picture_is_as_before():
    assert _media(LINE_IN)["artwork"] is None


def test_other_music_keeps_its_cover():
    line_in_picture.save(_png())
    media = _media("x-sonos-spotify:spotify%3atrack%3aabc?sid=9", "http://x/cover.jpg")
    assert media["artwork"] == "data:image/jpeg;base64,COVER"
