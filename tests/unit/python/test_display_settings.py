"""SYSTEM > Display: what the router keeps."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

import router as router_module
from lib.display_settings import VIEWS, DisplaySettings


def test_kept_across_restarts(tmp_path):
    path = str(tmp_path / "display.json")
    d = DisplaySettings(path)
    assert d.values == {}
    d.change({"playing_view": "edge"})
    assert d.save()
    assert DisplaySettings(path).values == {"playing_view": "edge"}


@pytest.mark.parametrize("bad", [
    {}, None, [], "edge", {"playing_view": "gone"}, {"playing_view": ["edge"]},
    {"other": 1}])
def test_nonsense_is_refused(tmp_path, bad):
    with pytest.raises(ValueError):
        DisplaySettings(str(tmp_path / "d.json")).change(bad)


@pytest.mark.parametrize("content", ["", "not json", "[]", '{"playing_view": "gone", "x": 1}'])
def test_a_broken_file_is_no_file(tmp_path, content):
    path = tmp_path / "d.json"
    path.write_text(content)
    assert DisplaySettings(str(path)).values == {}


def test_still_works_when_it_cannot_be_saved(tmp_path):
    d = DisplaySettings(str(tmp_path / "missing" / "d.json"))
    d.change({"playing_view": "dock"})
    assert not d.save() and d.values == {"playing_view": "dock"}


def test_views_are_the_uis_views():
    from pathlib import Path
    js = (Path(__file__).resolve().parents[3] / "web/js/display-settings.js").read_text()
    assert f"const VIEWS = {list(VIEWS)!r};" in js


def test_handler(monkeypatch, tmp_path):
    fake = MagicMock(display=DisplaySettings(str(tmp_path / "d.json")))
    fake.media.broadcast = AsyncMock()
    monkeypatch.setattr(router_module, "router_instance", fake)

    def ask(method, body=None):
        async def read():
            if isinstance(body, Exception):
                raise body
            return body
        r = asyncio.run(router_module.handle_display(MagicMock(method=method, json=read)))
        return r.status, json.loads(r.text)

    assert ask("GET") == (200, {})
    assert ask("POST", {"playing_view": "edge"}) == (200, {"playing_view": "edge"})
    fake.media.broadcast.assert_awaited_once_with("display_settings", {"playing_view": "edge"})
    assert ask("POST", {"playing_view": "x"})[0] == 400
    assert ask("POST", json.JSONDecodeError("x", "", 0))[0] == 400
    assert ask("GET") == (200, {"playing_view": "edge"})
