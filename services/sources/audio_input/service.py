#!/usr/bin/env python3
# BeoSound 5c
# SPDX-License-Identifier: GPL-3.0-or-later
"""
BeoSound 5c Audio Inputs (beo-source-inputs)

Plays sound cards and other PipeWire inputs (a record player on a USB card, a
tape deck on line-in, ...) as ordinary sources. Off unless config.json has an
"audio_inputs" section and the menu points at one of its entries:

    "menu":         { "RECORD PLAYER": "phono" },
    "audio_inputs": { "phono": { "name": "Record player",
                                 "device": "USB_Audio_CODEC" } }

One process serves every input; each is its own router source, with its
commands under /<id>/command. pw-loopback carries the sound to the default
output, so volume works as for any other local source. See docs/audio-inputs.md.

Port: 8783
"""

import array
import asyncio
import json
import logging
import math
import os
import re
import shutil
import signal
import sys
import time

from aiohttp import ClientSession, web

# Shared library (services/) — must come first so ``lib`` is importable.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from lib.background_tasks import BackgroundTaskSet
from lib.config import cfg
from lib.endpoints import AUDIO_INPUT_PORT, ROUTER_STATUS, ROUTER_TOUCH
from lib.source_base import SourceBase
from lib.source_registry import DEFAULT_SOURCE_PORTS
from lib.watchdog import sd_notify, watchdog_loop

logging.basicConfig(level=logging.INFO, format='[%(levelname)s] %(message)s')
log = logging.getLogger('beo-source-inputs')

ID_RE = re.compile(r"^[a-z][a-z0-9_]*$")
RESERVED_IDS = set(DEFAULT_SOURCE_PORTS) | {
    "playing", "scenes", "system", "showing", "security", "speaker_input", "home"}

DEVICE_POLL = 5.0          # how often to look for plugged/unplugged devices
WATCH_INTERVAL = 15.0      # how often silence and time limits are checked
START_CHECK = 0.4          # pw-loopback that dies this soon never worked
STOP_REGISTER_DELAY = 1.5  # let the router finish a source switch first
METER_RATE = 8000

DEFAULT_SILENCE_DB = -55.0
DEFAULT_SILENCE_MINUTES = 10.0
DEFAULT_MAX_MINUTES = 120.0


def _number(value, default, low, high):
    """Config number, or *default* if it isn't one."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value):
        return default
    return max(low, min(high, float(value)))


def menu_ids(menu) -> set:
    """Ids the menu refers to, parsed the way the router does."""
    ids = set()
    for title, value in (menu or {}).items():
        if isinstance(value, str):
            ids.add(value)
        elif isinstance(value, dict):
            ids.add(value.get("id", title.lower().replace(" ", "_")))
    return ids


def load_inputs(inputs, menu) -> dict:
    """The usable entries of ``audio_inputs`` that are in the menu."""
    wanted = menu_ids(menu)
    result = {}
    for input_id, conf in (inputs if isinstance(inputs, dict) else {}).items():
        if not ID_RE.match(input_id) or input_id in RESERVED_IDS:
            log.warning("audio_inputs: '%s' can't be used as an id — skipped", input_id)
        elif not isinstance(conf, dict) or not str(conf.get("device") or "").strip():
            log.warning("audio_inputs: '%s' has no device — skipped", input_id)
        elif input_id not in wanted:
            log.info("audio_inputs: '%s' is not in the menu — skipped", input_id)
        else:
            result[input_id] = conf
    return result


def find_node(dump, device: str) -> str | None:
    """Name of the PipeWire input matching *device* (part of its name)."""
    needle = device.strip().lower()
    names = []
    for obj in dump:
        props = (obj.get("info") or {}).get("props") or {}
        name = props.get("node.name", "")
        if props.get("media.class") == "Audio/Source" and name:
            if needle in name.lower() or needle in props.get("node.description", "").lower():
                names.append(name)
    return min(names) if names else None


def level_db(chunk: bytes) -> float:
    """RMS level of 16-bit samples in dB below full scale, ignoring DC."""
    samples = array.array("h", chunk[:len(chunk) // 2 * 2])
    if not samples:
        return -120.0
    mean = sum(samples) / len(samples)
    power = sum((s - mean) ** 2 for s in samples) / len(samples)
    return max(-120.0, 10 * math.log10(power / 32768.0 ** 2)) if power else -120.0


def with_death_signal(argv: list) -> list:
    """Have the kernel stop the child if this service is killed outright."""
    setpriv = shutil.which("setpriv")
    return [setpriv, "--pdeathsig", "TERM", *argv] if setpriv else argv


async def pw_dump():
    """PipeWire's objects, or None if it can't be asked right now."""
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            "pw-dump", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=4.0)
        return json.loads(out) if proc.returncode == 0 else None
    except (OSError, ValueError, asyncio.TimeoutError):
        return None
    finally:
        if proc and proc.returncode is None:
            proc.kill()
            await proc.wait()


async def end_process(proc):
    if proc is None or proc.returncode is not None:
        return
    try:
        proc.terminate()
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
    except ProcessLookupError:
        pass


class AudioInput(SourceBase):
    """One configured input."""

    port = AUDIO_INPUT_PORT
    player = "local"     # the sound goes to this device's own output
    menu_script = "audio_input"
    action_map = {"play": "play", "go": "toggle", "pause": "pause", "stop": "stop"}

    def __init__(self, input_id: str, conf: dict):
        self.id = input_id
        self.name = str(conf.get("name") or input_id.replace("_", " ").title())
        self.command_path = f"/{input_id}/command"
        super().__init__()
        self.device = str(conf["device"])
        self.icon = str(conf.get("icon") or "waveform")
        self.gain_db = _number(conf.get("gain_db"), 0.0, -40.0, 20.0)
        self.silence_db = _number(conf.get("silence_db"), DEFAULT_SILENCE_DB, -110.0, 0.0)
        self.silence_s = 60 * _number(conf.get("silence_minutes"), DEFAULT_SILENCE_MINUTES, 0, 1440)
        self.max_s = 60 * _number(conf.get("max_minutes"), DEFAULT_MAX_MINUTES, 0, 10080)

        self.node: str | None = None
        self.state = "idle"        # idle | playing | paused
        self.level: float | None = None
        self._lock = asyncio.Lock()
        self._generation = 0       # bumped by every play/pause/stop
        self._loopback = None
        self._meter = None
        self._last_sound = 0.0
        self._last_use = 0.0
        self._use_marker = None

    # ── Device ──

    async def device_seen(self, node: str | None):
        """Called with the input's current node name (None: unplugged)."""
        if node == self.node:
            return
        async with self._lock:
            self.node = node
            log.info("%s: %s", self.id, f"found {node}" if node else "not connected")
            await self._end_audio()
            self.state = "idle"
            self._generation += 1
            await self.register("available" if node else "gone")

    # ── Playing ──

    async def play(self):
        async with self._lock:
            if self.node is None:
                log.warning("%s: no input matches '%s'", self.id, self.device)
                return False
            if self.state == "playing":
                return True
            was = self.state
            # Registering stops the source that was playing, so do it first.
            await self.register("playing", auto_power=True)
            if await self._superseded():
                log.info("%s: another source was chosen meanwhile", self.id)
                return False
            if not await self._start_audio():
                await self.register("available")
                self.state = "idle"
                return False
            self._generation += 1
            self.state = "playing"
            now = time.monotonic()
            self._last_sound = self._last_use = now
            self._use_marker = None
            self._spawn(self._watch(self._generation), name=f"watch-{self.id}")
            await self._push(reason="track_change" if was == "idle" else "update")
            return True

    async def pause(self):
        async with self._lock:
            if self.state != "playing":
                return
            self._generation += 1
            self.state = "paused"
            await self._end_audio()
            await self.register("paused")
            await self._push(reason="update")

    async def halt(self, delay: float = 0.0):
        """Stop. The router sends stop in the middle of a source switch, where
        registering again would race it, so that part can be delayed."""
        async with self._lock:
            self._generation += 1
            self.state = "idle"
            await self._end_audio()
            generation = self._generation
        if delay:
            self._spawn(self._register_stopped(generation, delay), name=f"stopped-{self.id}")
        else:
            await self._register_stopped(generation, 0)

    async def _register_stopped(self, generation, delay):
        await asyncio.sleep(delay)
        async with self._lock:
            if generation == self._generation and self.node is not None:
                await self.register("available")

    async def _superseded(self) -> bool:
        """True if the router has given the speakers to another source."""
        status = await self._router_status()
        active = (status or {}).get("active_source")
        return active is not None and active != self.id

    async def _router_status(self):
        try:
            async with self._http_session.get(ROUTER_STATUS, timeout=3) as resp:
                return await resp.json() if resp.status == 200 else None
        except Exception:
            return None

    async def _push(self, reason):
        await self.post_media_update(title=self.name, state=self.state, reason=reason)

    # ── Audio ──

    def loopback_argv(self) -> list:
        # dont-fallback: without it an unplugged card is replaced by whatever
        # input is the default, e.g. a microphone.
        common = "state.restore-props=false state.restore-target=false"
        return ["pw-loopback", "-n", f"beo-input-{self.id}", "-C", self.node,
                "-i", f"{{ node.name=beo-input-{self.id}-capture node.dont-fallback=true {common} }}",
                "-o", f"{{ node.name=beo-input-{self.id} media.role=Music {common} }}"]

    def meter_argv(self) -> list:
        return ["pw-record", "--raw", "--target", self.node, "--rate", str(METER_RATE),
                "--channels", "1", "--format", "s16",
                "-P", f"{{ node.name=beo-input-{self.id}-meter node.dont-fallback=true "
                      "state.restore-props=false state.restore-target=false }", "-"]

    async def _start_audio(self) -> bool:
        try:
            self._loopback = await asyncio.create_subprocess_exec(
                *with_death_signal(self.loopback_argv()),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        except OSError as e:
            log.error("%s: can't start pw-loopback: %s", self.id, e)
            return False
        try:
            await asyncio.wait_for(self._loopback.wait(), timeout=START_CHECK)
        except asyncio.TimeoutError:
            pass
        else:
            log.error("%s: pw-loopback stopped at once (exit %s)",
                      self.id, self._loopback.returncode)
            self._loopback = None
            return False
        if self.gain_db:
            await self._apply_gain()
        self.level = None
        try:
            self._meter = await asyncio.create_subprocess_exec(
                *with_death_signal(self.meter_argv()),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            self._spawn(self._read_meter(self._meter), name=f"meter-{self.id}")
        except OSError as e:
            log.warning("%s: no silence detection: %s", self.id, e)
        return True

    async def _end_audio(self):
        loopback, meter = self._loopback, self._meter
        self._loopback = self._meter = None
        self.level = None
        await end_process(loopback)
        await end_process(meter)

    async def _apply_gain(self):
        name = f"beo-input-{self.id}"
        for _ in range(10):
            for obj in await pw_dump() or []:
                if ((obj.get("info") or {}).get("props") or {}).get("node.name") == name:
                    try:
                        proc = await asyncio.create_subprocess_exec(
                            "pw-cli", "s", str(obj["id"]), "Props",
                            f"{{ volume: {10 ** (self.gain_db / 20):.4f} }}",
                            stdout=asyncio.subprocess.DEVNULL,
                            stderr=asyncio.subprocess.DEVNULL)
                        await asyncio.wait_for(proc.wait(), timeout=3)
                    except (OSError, asyncio.TimeoutError) as e:
                        log.warning("%s: gain not set: %s", self.id, e)
                    return
            await asyncio.sleep(0.2)
        log.warning("%s: gain not set: stream not found", self.id)

    async def _read_meter(self, proc):
        while True:
            try:
                chunk = await proc.stdout.readexactly(METER_RATE * 2)   # one second
            except asyncio.IncompleteReadError:
                return
            if proc is not self._meter:
                return
            self.note_level(level_db(chunk))

    def note_level(self, db: float):
        self.level = db
        if db > self.silence_db:
            self._last_sound = time.monotonic()

    # ── Standby ──

    async def _watch(self, generation):
        """While playing: keep auto-standby away, and stop when it's over."""
        while True:
            await asyncio.sleep(WATCH_INTERVAL)
            if generation != self._generation:
                return
            if self._loopback is not None and self._loopback.returncode is not None:
                log.warning("%s: pw-loopback stopped", self.id)
                await self.halt()
                return
            self.note_use(await self._router_status())
            if generation != self._generation:
                return
            reason = self.over(time.monotonic())
            if reason:
                log.info("%s: stopping, %s", self.id, reason)
                await self.halt()
                return
            if self.keep_awake(time.monotonic()):
                await self._touch()

    def note_use(self, status):
        """A changed volume, view or source action means someone is there."""
        if not status:
            return
        marker = tuple(status.get(k) for k in ("volume", "active_view", "latest_action_ts"))
        if self._use_marker is not None and marker != self._use_marker:
            self._last_use = time.monotonic()
        self._use_marker = marker

    def over(self, now) -> str | None:
        """Why playing should end, or None. A limit of 0 means no limit, and
        without a meter reading there is no silence to speak of."""
        if self.max_s and now - self._last_use >= self.max_s:
            return f"unattended for {self.max_s / 60:.0f} min"
        if self.silence_s and self.level is not None and now - self._last_sound >= self.silence_s:
            return f"silent for {self.silence_s / 60:.0f} min"
        return None

    def keep_awake(self, now) -> bool:
        if self.level is None or not self.silence_s:
            return True
        return now - self._last_sound < 2 * WATCH_INTERVAL

    async def _touch(self):
        try:
            async with self._http_session.post(ROUTER_TOUCH, timeout=3):
                pass
        except Exception as e:
            log.debug("touch failed: %s", e)

    # ── Router interface ──

    async def handle_activate(self, data: dict):
        await self.play()

    async def handle_command(self, cmd: str, data: dict) -> dict:
        self._last_use = time.monotonic()
        if cmd == "toggle":
            cmd = "pause" if self.state == "playing" else "play"
        if cmd == "play":
            await self.play()
        elif cmd == "pause":
            await self.pause()
        elif cmd == "stop":
            await self.halt(STOP_REGISTER_DELAY)
        else:
            return {"status": "error", "message": f"Unknown: {cmd}"}
        return {"state": self.state}

    async def handle_resync(self) -> dict:
        if self.node is None:
            return {"status": "ok", "resynced": False}
        if self.state == "idle":
            await self.register("available")
        else:
            await self.register(self.state)
            await self._push(reason="resync")
        return {"status": "ok", "resynced": True}

    async def handle_status(self) -> dict:
        return {
            "source": self.id, "name": self.name, "icon": self.icon,
            "connected": self.node is not None, "play_state": self.state,
            "level_db": None if self.level is None else round(self.level, 1),
        }


class AudioInputService:
    """Hosts the inputs: one HTTP server and one device poll for all of them."""

    def __init__(self, inputs: dict):
        self.inputs = {i: AudioInput(i, conf) for i, conf in inputs.items()}
        self._runner = None
        self._session = None
        self._tasks = BackgroundTaskSet(log, label="audio-inputs")

    def make_app(self) -> web.Application:
        app = web.Application()
        for source in self.inputs.values():
            base = f"/{source.id}"
            app.router.add_get(f"{base}/status", source._handle_status_route)
            app.router.add_post(f"{base}/command", source._handle_command_route)
            app.router.add_options(f"{base}/command", source._handle_cors)
            app.router.add_get(f"{base}/queue", source._handle_queue_route)
        app.router.add_get("/resync", self._handle_resync)
        return app

    async def _handle_resync(self, request):
        ids = []
        for source in self.inputs.values():
            if (await source.handle_resync())["resynced"]:
                ids.append(source.id)
        return web.json_response(
            {"status": "ok", "resynced": bool(ids), "source_ids": ids})

    async def look_for_devices(self):
        dump = await pw_dump()
        if dump is None:       # PipeWire restarting: no news
            return
        for source in self.inputs.values():
            await source.device_seen(find_node(dump, source.device))

    async def _device_loop(self):
        while True:
            try:
                await self.look_for_devices()
            except Exception:
                log.exception("Device check failed")
            await asyncio.sleep(DEVICE_POLL)

    async def run(self):
        self._session = ClientSession()
        for source in self.inputs.values():
            source._http_session = self._session
        self._runner = web.AppRunner(self.make_app(), access_log=None)
        await self._runner.setup()
        await web.TCPSite(self._runner, "0.0.0.0", AUDIO_INPUT_PORT).start()
        log.info("Inputs on port %d: %s", AUDIO_INPUT_PORT, ", ".join(self.inputs))

        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        self._tasks.spawn(watchdog_loop(), name="watchdog")
        self._tasks.spawn(self._device_loop(), name="devices")
        try:
            await stop.wait()
        finally:
            await self._tasks.cancel_all()
            for source in self.inputs.values():
                await source._background_tasks.cancel_all()
                await source._end_audio()
                await source.register("gone", _retries=1)
            await self._runner.cleanup()
            await self._session.close()


def main():
    inputs = load_inputs(cfg("audio_inputs", default=None), cfg("menu"))
    player = str(cfg("player", "type", default="local") or "local").lower()
    reason = None
    if not inputs:
        reason = "no audio inputs configured"
    elif player not in ("local", "none"):
        reason = f"audio inputs play on this device, but the player is {player}"
    if reason:
        log.info("%s — exiting", reason)
        sd_notify(f"READY=1\nSTATUS={reason}")
        sd_notify("STOPPING=1")
        return
    asyncio.run(AudioInputService(inputs).run())


if __name__ == "__main__":
    main()
