"""INPUT menu entry (router) and /mixer/input persistence (masterlink)."""

import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "..", "services"))

import router as router_mod  # noqa: E402


def menu_for(monkeypatch, volume, menu=None):
    conf = {"volume": volume, "player": {"type": "local"},
            "menu": menu or {"PLAYING": "playing", "SYSTEM": "system"}}

    def fake_cfg(*keys, default=None):
        node = conf
        for k in keys:
            if not isinstance(node, dict) or k not in node:
                return default
            node = node[k]
        return node

    monkeypatch.setattr(router_mod, "cfg", fake_cfg)
    r = router_mod.EventRouter()
    r._parse_menu()
    return r.get_menu()["items"]


def test_input_is_offered_for_beolab5_on_powerlink(monkeypatch):
    items = menu_for(monkeypatch, {"type": "powerlink", "speaker_type": "beolab5"})
    assert [i["id"] for i in items] == ["playing", "speaker_input", "system"]
    entry = items[1]
    assert entry["title"] == "INPUT"
    assert entry["type"] == "webpage"
    assert entry["url"] == "softarc/speaker_input.html"


@pytest.mark.parametrize("volume", [
    {"type": "powerlink"},
    {"type": "powerlink", "speaker_type": ""},
    {"type": "sonos", "speaker_type": "beolab5"},
    {"type": "beolab5"},
    {},
])
def test_input_is_hidden_otherwise(monkeypatch, volume):
    items = menu_for(monkeypatch, volume)
    assert "speaker_input" not in [i["id"] for i in items]


def test_own_entry_is_not_duplicated(monkeypatch):
    menu = {"SPEAKERS IN": {"id": "speaker_input", "url": "softarc/speaker_input.html"},
            "SYSTEM": "system"}
    items = menu_for(monkeypatch, {"type": "powerlink", "speaker_type": "beolab5"}, menu)
    assert [i["title"] for i in items] == ["SPEAKERS IN", "SYSTEM"]


def test_choice_is_saved_and_the_rest_of_the_config_kept(tmp_path, monkeypatch):
    masterlink = pytest.importorskip("masterlink")
    import lib.config as config
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"device": "X", "volume": {"type": "powerlink", "max": 80}}))
    monkeypatch.setattr(config, "_SEARCH_PATHS", [str(path)])
    pc2 = masterlink.PC2Device()
    asyncio.run(pc2._save_speaker_input("powerlink"))
    assert json.loads(path.read_text()) == {
        "device": "X", "volume": {"type": "powerlink", "max": 80, "speaker_input": "powerlink"}}
    assert os.listdir(tmp_path) == ["config.json"]
