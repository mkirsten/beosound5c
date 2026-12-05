"""Audio inputs (services/sources/audio_input): config, switching, standby.

PipeWire's commands are replaced by small scripts, so no sound is touched.
"""

import asyncio
import json
import math
import os
import struct
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from lib.source_registry import SourceRegistry
from sources.audio_input import service as mod

NODE = "alsa_input.usb-Some_USB_Audio_CODEC-00.analog-stereo-input"


def _run(coro):
    return asyncio.run(coro)


def _node(name, cls="Audio/Source", desc=""):
    return {"id": 1, "info": {"props": {
        "node.name": name, "media.class": cls, "node.description": desc}}}


# ── Config ──

def test_nothing_configured_is_off():
    assert mod.load_inputs(None, {"CD": "cd"}) == {}
    assert mod.load_inputs({}, {"CD": "cd"}) == {}


def test_only_valid_entries_in_the_menu_are_used():
    inputs = {
        "phono": {"device": "x"}, "tape": {"device": "y"}, "unlisted": {"device": "z"},
        "nodevice": {}, "Bad Id": {"device": "x"}, "spotify": {"device": "x"},
        "system": {"device": "x"}, "text": "x",
    }
    menu = {"RECORDS": "phono", "TAPE": {"id": "tape", "source": "a.aux"},
            "N": "nodevice", "B": "Bad Id", "S": "spotify", "SYS": "system", "T": "text"}
    assert set(mod.load_inputs(inputs, menu)) == {"phono", "tape"}


def test_bad_numbers_fall_back():
    s = mod.AudioInput("phono", {"device": "x", "gain_db": "loud",
                                 "silence_minutes": float("nan"), "max_minutes": True})
    assert (s.gain_db, s.silence_s, s.max_s) == (0.0, 600, 7200)


def test_find_node_matches_inputs_only():
    dump = [_node("alsa_output.usb_codec", "Audio/Sink"), _node(NODE, desc="Codec Stereo"),
            {"id": 3, "info": None}]
    assert mod.find_node(dump, "usb_audio_codec") == NODE
    assert mod.find_node(dump, "codec stereo") == NODE
    assert mod.find_node(dump, "behringer") is None


def test_level():
    assert mod.level_db(b"\0\0" * 100) == -120.0
    assert mod.level_db(b"") == -120.0
    assert mod.level_db(struct.pack("<100h", *[1000] * 100)) == -120.0   # DC only
    sine = [int(3276.8 * math.sin(i / 5)) for i in range(8000)]
    assert mod.level_db(struct.pack("<8000h", *sine)) == pytest.approx(-23, abs=0.2)


def test_never_falls_back_to_another_input():
    s = mod.AudioInput("phono", {"device": "x"})
    s.node = NODE
    assert "node.dont-fallback=true" in " ".join(s.loopback_argv())
    assert "node.dont-fallback=true" in " ".join(s.meter_argv())


# ── Standby rules ──

@pytest.fixture
def playing():
    s = mod.AudioInput("phono", {"device": "x"})
    s._last_sound = s._last_use = 1000.0
    s.level = -80.0
    return s


def test_silence_and_unattended_limits(playing):
    assert playing.over(1000 + 599) is None
    assert "silent" in playing.over(1000 + 601)
    playing._last_sound = 9000.0
    assert "unattended" in playing.over(1000 + 7201)


def test_zero_means_no_limit(playing):
    playing.silence_s = playing.max_s = 0
    assert playing.over(1e9) is None
    assert playing.keep_awake(1e9)


def test_no_meter_is_not_silence(playing):
    playing.level = None
    assert playing.over(1000 + 3600) is None
    assert playing.keep_awake(1000 + 3600)


def test_router_is_kept_awake_only_by_sound(playing):
    assert playing.keep_awake(1000 + 20)
    assert not playing.keep_awake(1000 + 60)


def test_sound_above_threshold_counts(playing):
    playing.note_level(-70)
    assert playing._last_sound == 1000.0
    playing.note_level(-30)
    assert playing._last_sound > 1000.0 or time.monotonic() < 1000.0


def test_changed_volume_counts_as_use(playing):
    status = {"volume": 30, "active_view": "menu/playing", "latest_action_ts": 1}
    playing._last_use = -1.0
    playing.note_use(status)
    playing.note_use(dict(status))
    playing.note_use(None)
    assert playing._last_use == -1.0
    playing.note_use({**status, "volume": 33})
    assert playing._last_use > 0


# ── Playing, with fake commands ──

@pytest.fixture
def fake_pw(tmp_path, monkeypatch):
    (tmp_path / "bin").mkdir()

    def script(name, body):
        p = tmp_path / "bin" / name
        p.write_text("#!/bin/sh\n" + body)
        p.chmod(0o755)
    script("pw-loopback", f'echo $$ >> {tmp_path}/loopback.pids\nexec sleep 60\n')
    script("pw-record", "exec sleep 60\n")
    script("pw-dump", f"cat <<'X'\n{json.dumps([_node(NODE)])}\nX\n")
    # with_death_signal() wraps commands in setpriv where it exists (Linux,
    # CI) and not elsewhere (macOS). Use the wrapped form everywhere, so the
    # tests take the same path on every machine.
    script("setpriv", 'shift 2\nexec "$@"\n')
    monkeypatch.setenv("PATH", f"{tmp_path}/bin:{os.environ['PATH']}")
    monkeypatch.setattr(mod, "START_CHECK", 0.2)
    monkeypatch.setattr(mod, "STOP_REGISTER_DELAY", 0.2)

    # The pw-loopback pids, as the service starts them. Not read back from
    # loopback.pids: the script may not have written it yet when the test
    # looks (flaky under load). setpriv and `exec sleep` both exec, so the
    # process keeps one pid throughout. pw-loopback comes after setpriv's
    # options, so look for it anywhere in the command, not just first.
    started = []
    real_exec = asyncio.create_subprocess_exec

    async def spy_exec(*args, **kwargs):
        proc = await real_exec(*args, **kwargs)
        if "pw-loopback" in args:
            started.append(proc.pid)
        return proc
    monkeypatch.setattr(mod.asyncio, "create_subprocess_exec", spy_exec)
    script.pids = lambda: list(started)
    return script


def _source(active="phono"):
    s = mod.AudioInput("phono", {"device": "USB_Audio_CODEC", "name": "Record player"})
    s.states = []

    async def register(state, **kw):
        s.states.append(state)
    s.register = register
    s.post_media_update = AsyncMock()
    s._router_status = AsyncMock(return_value={"active_source": active})
    return s


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def test_play_pause_stop(fake_pw):
    async def go():
        s = _source()
        await s.device_seen(NODE)
        assert s.states == ["available"]
        assert (await s.handle_command("toggle", {}))["state"] == "playing"
        pid = fake_pw.pids()[0]
        assert _alive(pid)
        assert (await s.handle_command("toggle", {}))["state"] == "paused"
        assert not _alive(pid)
        assert (await s.handle_command("play", {}))["state"] == "playing"
        assert (await s.handle_command("stop", {}))["state"] == "idle"
        assert not any(map(_alive, fake_pw.pids()))
        assert s.states[-1] == "playing"          # not while the router switches
        await asyncio.sleep(0.4)
        assert s.states == ["available", "playing", "paused", "playing", "available"]
        await s._background_tasks.cancel_all()
    _run(go())


def test_playing_again_cancels_the_late_stop(fake_pw):
    async def go():
        s = _source()
        await s.device_seen(NODE)
        await s.play()
        await s.handle_command("stop", {})
        await s.play()
        await asyncio.sleep(0.4)
        assert s.states == ["available", "playing", "playing"]
        await s.halt()
        await s._background_tasks.cancel_all()
    _run(go())


def test_unplugged_while_playing(fake_pw):
    async def go():
        s = _source()
        await s.device_seen(NODE)
        await s.play()
        await s.device_seen(None)
        assert s.states[-1] == "gone" and s.state == "idle"
        assert not any(map(_alive, fake_pw.pids()))
        assert await s.play() is False
        await s.device_seen(NODE)
        assert s.states[-1] == "available"
        await s._background_tasks.cancel_all()
    _run(go())


def test_never_plays_over_a_newer_choice(fake_pw, tmp_path):
    async def go():
        s = _source(active="spotify")
        await s.device_seen(NODE)
        assert await s.play() is False
        assert s.state == "idle"
        assert not (tmp_path / "loopback.pids").exists()
    _run(go())


def test_failed_loopback_is_reported(fake_pw):
    fake_pw("pw-loopback", "exit 1\n")

    async def go():
        s = _source()
        await s.device_seen(NODE)
        assert await s.play() is False
        assert s.states == ["available", "playing", "available"] and s.state == "idle"
    _run(go())


def test_silence_stops_playing(fake_pw, monkeypatch):
    monkeypatch.setattr(mod, "WATCH_INTERVAL", 0.1)

    async def go():
        s = _source()
        s._touch = AsyncMock()
        await s.device_seen(NODE)
        await s.play()
        await asyncio.sleep(0.25)
        assert s._touch.await_count >= 1 and s.state == "playing"
        s.silence_s, s.level, s._last_sound = 1, -90.0, time.monotonic() - 5
        await asyncio.sleep(0.4)
        assert s.state == "idle" and s.states[-1] == "available"
        assert not any(map(_alive, fake_pw.pids()))
        await s._background_tasks.cancel_all()
    _run(go())


def test_pw_dump_failure_is_no_news(fake_pw):
    fake_pw("pw-dump", "exit 1\n")

    async def go():
        svc = mod.AudioInputService({"phono": {"device": "x"}})
        svc.inputs["phono"].device_seen = AsyncMock()
        await svc.look_for_devices()
        svc.inputs["phono"].device_seen.assert_not_awaited()
    _run(go())


# ── Router side ──

def test_registers_with_its_own_command_url_and_shared_script():
    async def go():
        s = mod.AudioInput("phono", {"device": "x"})
        resp = MagicMock()
        resp.__aenter__ = AsyncMock(return_value=MagicMock(status=200))
        resp.__aexit__ = AsyncMock(return_value=False)
        s._http_session = MagicMock()
        s._http_session.post = MagicMock(return_value=resp)
        await s.register("available")
        payload = s._http_session.post.call_args.kwargs["json"]
        assert payload["command_url"].endswith(":8783/phono/command")
        assert payload["menu_script"] == "audio_input"
    _run(go())


def test_registry_passes_the_script_to_the_menu():
    async def go():
        reg = SourceRegistry()
        router = MagicMock()
        router.media.broadcast = AsyncMock()
        router._get_config_title.return_value = "RECORD PLAYER"
        router._get_after.return_value = None
        await reg.update("phono", "available", router, menu_script="audio_input")
        assert reg.get("phono").to_menu_item()["script"] == "audio_input"
        assert router.media.broadcast.await_args.args[1]["script"] == "audio_input"
        await reg.update("cd", "available", router)
        assert "script" not in reg.get("cd").to_menu_item()
        assert "script" not in router.media.broadcast.await_args.args[1]
    _run(go())


def test_http_routes(fake_pw):
    from aiohttp.test_utils import TestClient, TestServer

    async def go():
        svc = mod.AudioInputService({"phono": {"device": "x", "icon": "vinyl-record"},
                                     "tape": {"device": "y"}})
        phono = _source()
        svc.inputs["phono"] = phono
        async with TestClient(TestServer(svc.make_app())) as c:
            assert (await (await c.get("/phono/status")).json())["connected"] is False
            await phono.device_seen(NODE)
            r = await c.post("/phono/command", json={"action": "activate", "action_ts": 5})
            assert (await r.json())["status"] == "ok" and phono.state == "playing"
            assert (await (await c.get("/resync")).json())["source_ids"] == ["phono"]
            await c.post("/phono/command", json={"action": "stop"})
            assert phono.state == "idle"
            assert (await c.post("/other/command", json={})).status == 404
        await phono._background_tasks.cancel_all()
    _run(go())
