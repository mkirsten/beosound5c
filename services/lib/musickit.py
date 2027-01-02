"""MusicKit backend — Apple Music on the local player.

Apple Music streams are DRM-protected, so neither mpv nor go-librespot can
play them. On Linux the only client that can is a browser: Apple's own web
player (MusicKit JS) decrypts with Widevine, which Chromium supports. This
module runs that web player in a headless Chromium of its own and drives it
over a WebSocket.

    LocalPlayer ──WebSocket──▶ musickit_host.html (headless Chromium)
                                     │
                                     └─ audio ──▶ PipeWire ──▶ beo_tone_sink

It is a separate Chromium rather than a hidden page in the UI's kiosk for two
reasons. The UI can be open in more than one browser at once (the kiosk, a
Cast mirror, a laptop), and each would start playing. And a UI reload would
cut the music.

Requirements, checked by ``unavailable_reason()``:
  * ``chromium`` — already there, the UI runs in it
  * the Widevine CDM in /opt/WidevineCdm (``libwidevinecdm0`` on Raspberry Pi OS)

Chromium does not register a system Widevine by itself. It looks for a hint
file in the profile that says where the CDM is; ``_prepare_profile`` writes it.
Without that file Widevine is simply absent, headless or not, which is easy
to mistake for "headless Chromium cannot do DRM". It can.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import time

from aiohttp import web, WSMsgType

from .background_tasks import BackgroundTaskSet

log = logging.getLogger('beo-player-local.musickit')

WIDEVINE_DIR = '/opt/WidevineCdm'
PROFILE_DIR = '/tmp/beo-musickit-profile'
HOST_PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         'musickit_host.html')

# How long a cold start may take before play() gives up: Chromium, MusicKit
# from Apple's CDN, then configure. Sources allow a play call 15 s.
READY_TIMEOUT = 12.0
COMMAND_TIMEOUT = 12.0
# The browser costs 300 to 400 MB while it runs, so it is started by the first
# play and shut down again this long after the music stops. A paused track
# keeps it: resuming has to pick up where it left off.
IDLE_SHUTDOWN = 600.0
_LOOPBACK = ('127.0.0.1', '::1')

# https://music.apple.com/<storefront>/<kind>/<slug>/<id> — the slug is
# optional, and a song can also be an album link with ?i=<song id>.
_URL_RE = re.compile(
    r'^https?://music\.apple\.com/(?P<sf>[a-z]{2})/'
    r'(?P<kind>song|album|playlist)/(?:[^/?#]+/)?(?P<id>[A-Za-z0-9.\-_]+)'
    r'(?:\?(?P<query>[^#]*))?')


def parse_url(url: str) -> dict | None:
    """Split an Apple Music link into what MusicKit's setQueue wants.

    Returns {'storefront', 'kind', 'id'} with kind one of song/album/playlist,
    or None for anything that is not an Apple Music link.
    """
    m = _URL_RE.match(url or '')
    if not m:
        return None
    kind, item_id = m.group('kind'), m.group('id')
    # An album link with ?i= points at one song on that album.
    for part in (m.group('query') or '').split('&'):
        if part.startswith('i=') and part[2:].isdigit():
            kind, item_id = 'song', part[2:]
    return {'storefront': m.group('sf'), 'kind': kind, 'id': item_id}


def build_queue(uri: str, track_uri: str | None = None,
                track_uris: list | None = None) -> dict | None:
    """Turn a player play() call into one MusicKit queue command.

    A list of songs plays as a queue starting at ``track_uri``. A single
    playlist or album link plays as that container. Links that are not
    Apple Music are dropped from a list rather than failing all of it.
    """
    if track_uris:
        songs, start = [], 0
        for u in track_uris:
            p = parse_url(u)
            if not p or p['kind'] != 'song':
                continue
            if u == track_uri:
                start = len(songs)
            songs.append(p['id'])
        if songs:
            return {'songs': songs, 'start': start}
    p = parse_url(uri)
    if not p:
        return None
    if p['kind'] == 'song':
        return {'songs': [p['id']], 'start': 0}
    return {p['kind']: p['id'], 'start': 0}


def unavailable_reason() -> str | None:
    """Why this backend cannot run here, or None if it can."""
    if not _chromium_binary():
        return 'chromium is not installed'
    if not os.path.isfile(os.path.join(WIDEVINE_DIR, 'manifest.json')):
        return ('the Widevine CDM is not installed '
                '(apt install libwidevinecdm0)')
    return None


def _chromium_binary() -> str | None:
    for name in ('chromium-browser', 'chromium'):
        path = shutil.which(name)
        if path:
            return path
    return None


def _prepare_profile():
    """A fresh profile with the hint that tells Chromium where Widevine is.

    The profile lives in /tmp and is rebuilt on every start: nothing in it is
    worth keeping (the page gets its tokens from us each time it loads), and
    a profile on the SD card would be written to for no reason.
    """
    shutil.rmtree(PROFILE_DIR, ignore_errors=True)
    hint_dir = os.path.join(PROFILE_DIR, 'WidevineCdm')
    os.makedirs(hint_dir, exist_ok=True)
    with open(os.path.join(hint_dir,
                           'latest-component-updated-widevine-cdm'), 'w') as f:
        json.dump({'Path': WIDEVINE_DIR}, f)


class MusicKitBackend:
    """Runs the MusicKit host page and speaks to it.

    ``session`` is a callable returning the credentials the page needs:
    {'developer_token', 'user_token', 'storefront'}, or None when Apple Music
    is not set up. ``on_event(kind, data)`` is awaited for 'track', 'state',
    'error' and 'gone' (the browser died).

    The browser is started by the first play() and closed again after
    IDLE_SHUTDOWN without music, so it costs nothing while unused.
    """

    def __init__(self, port: int, session, on_event):
        self._port = port
        self._session = session
        self._on_event = on_event
        self._chromium: asyncio.subprocess.Process | None = None
        self._supervisor: asyncio.Task | None = None
        self._idle_watch: asyncio.Task | None = None
        self._last_active = 0.0
        self._tasks = BackgroundTaskSet(log, label='musickit')
        self._start_lock = asyncio.Lock()
        self._stopping = False
        self._ws: web.WebSocketResponse | None = None
        self._ready = asyncio.Event()
        self._hello: dict = {}
        self._pending: dict[int, asyncio.Future] = {}
        self._next_id = 0
        self._session_key: str | None = None
        self.state = 'stopped'
        self.track: dict = {}
        self._time: tuple[int, int, float] | None = None  # pos, dur, stamp

    # ── availability ──

    @property
    def running(self) -> bool:
        return self._chromium is not None and self._chromium.returncode is None

    @property
    def ready(self) -> bool:
        return self.running and self._ready.is_set()

    # ── HTTP surface for the host page ──

    def add_routes(self, app: web.Application):
        app.router.add_get('/musickit/host', self._handle_host)
        app.router.add_get('/musickit/session', self._handle_session)
        app.router.add_get('/musickit/ws', self._handle_ws)

    @staticmethod
    def _local_only(request: web.Request):
        # The session carries the Music User Token. Only the host page on
        # this machine has any business reading it or driving playback.
        if request.remote not in _LOOPBACK:
            raise web.HTTPForbidden(text='local only')

    async def _handle_host(self, request: web.Request) -> web.Response:
        self._local_only(request)
        with open(HOST_PAGE, encoding='utf-8') as f:
            return web.Response(text=f.read(), content_type='text/html',
                                headers={'Cache-Control': 'no-store'})

    async def _handle_session(self, request: web.Request) -> web.Response:
        self._local_only(request)
        session = self._session() or {}
        self._session_key = self._key(session)
        return web.json_response(session,
                                 headers={'Cache-Control': 'no-store'})

    async def _handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        self._local_only(request)
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(request)
        if self._ws is not None and not self._ws.closed:
            await self._ws.close()
        self._ws = ws
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    await self._on_message(json.loads(msg.data))
                except Exception as e:
                    log.warning("Bad message from host page: %s", e)
        finally:
            if self._ws is ws:
                self._ws = None
                self._ready.clear()
                self._fail_pending('host page disconnected')
        return ws

    async def _on_message(self, msg: dict):
        kind = msg.get('type')
        if kind == 'reply':
            fut = self._pending.pop(msg.get('id'), None)
            if fut and not fut.done():
                fut.set_result(msg)
        elif kind == 'ready':
            self._hello = msg
            if not msg.get('widevine'):
                log.error("Chromium did not load Widevine — Apple Music "
                          "cannot play. Is %s intact?", WIDEVINE_DIR)
            if not msg.get('authorized'):
                log.error("MusicKit did not accept the stored Apple Music "
                          "login — connect the account again on the setup page")
            log.info("MusicKit %s ready (storefront %s, authorized=%s, "
                     "widevine=%s)", msg.get('version'), msg.get('storefront'),
                     msg.get('authorized'), msg.get('widevine'))
            self._ready.set()
        elif kind == 'time':
            self._last_active = time.monotonic()
            self._time = (int(msg.get('position_ms') or 0),
                          int(msg.get('duration_ms') or 0), time.monotonic())
        elif kind == 'state':
            # Re-anchor the clock on every change, read under the old state:
            # a pause freezes it where it was, a resume starts it from there.
            now = self.position()
            self._last_active = time.monotonic()
            self.state = msg.get('state') or 'stopped'
            if now:
                self._time = (now[0], now[1], time.monotonic())
            await self._on_event('state', {'state': self.state})
        elif kind == 'track':
            self.track = msg
            self._time = (0, int(msg.get('duration_ms') or 0), time.monotonic())
            await self._on_event('track', msg)
        elif kind == 'error':
            log.warning("MusicKit: %s (%s)", msg.get('message'), msg.get('code'))
            await self._on_event('error', msg)
        elif kind == 'log':
            log.info("host: %s", msg.get('message'))

    # ── process lifecycle ──

    async def start(self) -> bool:
        """Start the browser if it is not running. True once it is up."""
        async with self._start_lock:
            if self.running:
                return True
            reason = unavailable_reason()
            if reason:
                log.warning("Apple Music playback unavailable: %s", reason)
                return False
            self._stopping = False
            try:
                await self._launch()
            except Exception as e:
                log.error("Could not start the MusicKit browser: %s", e)
                await self._kill()
                return False
            self._last_active = time.monotonic()
            if not self._supervisor or self._supervisor.done():
                self._supervisor = self._tasks.spawn(
                    self._supervise(), name='musickit_supervisor')
            if not self._idle_watch or self._idle_watch.done():
                self._idle_watch = self._tasks.spawn(
                    self._watch_idle(), name='musickit_idle')
            return True

    async def _launch(self):
        await asyncio.get_running_loop().run_in_executor(None, _prepare_profile)
        self._ready.clear()

        env = os.environ.copy()
        env.setdefault('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')
        self._chromium = await asyncio.create_subprocess_exec(
            _chromium_binary(),
            '--headless=new',
            f'--user-data-dir={PROFILE_DIR}',
            '--no-first-run', '--no-default-browser-check',
            # Nothing ever clicks in this browser, so playback has to be
            # allowed to start without a gesture.
            '--autoplay-policy=no-user-gesture-required',
            '--disable-gpu', '--disable-component-update',
            '--password-store=basic',
            '--disable-features=Translate,MediaRouter',
            f'http://localhost:{self._port}/musickit/host',
            env=env, start_new_session=True,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL)
        log.info("MusicKit browser started (pid %d)", self._chromium.pid)

    async def _supervise(self):
        """Bring the browser back when something kills it.

        The UI's own start-up does: ui.sh clears the way for the kiosk with
        ``pkill -f chromium``, which matches this browser as well.
        """
        delay = 2.0
        while not self._stopping:
            if self._chromium is None:
                return
            await self._chromium.wait()
            if self._stopping:
                return
            log.warning("MusicKit browser exited (code %s) — restarting in %.0f s",
                        self._chromium.returncode, delay)
            was_playing = self.state == 'playing'
            self._reset_state()
            await self._on_event('gone', {'was_playing': was_playing})
            await self._kill()
            await asyncio.sleep(delay)
            if self._stopping:
                return
            started = time.monotonic()
            if not await self.start():
                return
            # Back off while it keeps dying straight away, so a broken
            # install does not spin.
            delay = 2.0 if time.monotonic() - started > 60 else min(delay * 2, 60)

    async def _watch_idle(self):
        """Shut the browser down once nothing has played for a while."""
        while self.running and not self._stopping:
            await asyncio.sleep(30)
            if self.state != 'stopped' or self._pending:
                continue
            if time.monotonic() - self._last_active < IDLE_SHUTDOWN:
                continue
            log.info("Nothing played for %.0f min — closing the MusicKit "
                     "browser until it is needed again", IDLE_SHUTDOWN / 60)
            # Not stop(): that cancels this very task before it is done.
            self._stopping = True
            await self._kill()
            self._reset_state()
            return

    def _reset_state(self):
        self._ready.clear()
        self.state = 'stopped'
        self.track = {}
        self._time = None
        self._fail_pending('browser exited')

    async def stop(self):
        self._stopping = True
        await self._tasks.cancel_all()
        self._supervisor = None
        self._idle_watch = None
        await self._kill()
        self._reset_state()

    async def _kill(self):
        proc, self._chromium = self._chromium, None
        if proc is None or proc.returncode is not None:
            return
        # Chromium is a tree of processes; signal the whole group.
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(proc.wait(), timeout=3)
        except asyncio.TimeoutError:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    # ── commands ──

    @staticmethod
    def _key(session: dict) -> str:
        raw = '|'.join(str(session.get(k) or '') for k in
                       ('developer_token', 'user_token', 'storefront'))
        return hashlib.sha256(raw.encode()).hexdigest()

    def _fail_pending(self, why: str):
        for fut in self._pending.values():
            if not fut.done():
                fut.set_result({'ok': False, 'error': why})
        self._pending.clear()

    async def _ensure_ready(self) -> bool:
        if not await self.start():
            return False
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=READY_TIMEOUT)
        except asyncio.TimeoutError:
            log.error("MusicKit host page did not come up within %.0f s",
                      READY_TIMEOUT)
            return False
        # The page read its credentials when it loaded. If the account was
        # reconnected or the developer token renewed since, load it again.
        if self._session_key and self._key(self._session() or {}) != self._session_key:
            log.info("Apple Music credentials changed — reloading host page")
            self._ready.clear()
            await self._send({'cmd': 'reload'})
            try:
                await asyncio.wait_for(self._ready.wait(), timeout=READY_TIMEOUT)
            except asyncio.TimeoutError:
                return False
        return True

    async def _send(self, payload: dict) -> bool:
        ws = self._ws
        if ws is None or ws.closed:
            return False
        try:
            await ws.send_json(payload)
            return True
        except Exception as e:
            log.debug("send failed: %s", e)
            return False

    async def _command(self, cmd: str, **args) -> dict:
        if not self.ready:
            return {'ok': False, 'error': 'not ready'}
        self._next_id += 1
        msg_id = self._next_id
        fut = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = fut
        if not await self._send({'id': msg_id, 'cmd': cmd, **args}):
            self._pending.pop(msg_id, None)
            return {'ok': False, 'error': 'not connected'}
        try:
            return await asyncio.wait_for(fut, timeout=COMMAND_TIMEOUT)
        except asyncio.TimeoutError:
            self._pending.pop(msg_id, None)
            return {'ok': False, 'error': 'timeout'}

    async def prepare(self) -> bool:
        """Bring the browser up and check it can play. Makes no sound.

        Everything that can go wrong before a queue is started goes wrong
        here: not installed, the browser will not start, the login is not
        accepted, Widevine did not load. The player calls this before it
        silences whatever else is playing, so a start that was never going
        to work does not cost the listener their music.
        """
        if not await self._ensure_ready():
            return False
        self._last_active = time.monotonic()
        if not self._hello.get('authorized') or not self._hello.get('widevine'):
            log.error("Apple Music cannot play: %s",
                      self._hello.get('error')
                      or ('Widevine did not load' if not self._hello.get('widevine')
                          else 'the stored login was not accepted'))
            return False
        return True

    async def play(self, queue: dict) -> bool:
        """Start a queue from build_queue(). False if it could not start."""
        if not await self.prepare():
            return False
        reply = await self._command('play', **queue)
        if not reply.get('ok'):
            log.error("MusicKit could not start playback: %s (%s)",
                      reply.get('error'), reply.get('code'))
        return bool(reply.get('ok'))

    async def _simple(self, cmd: str) -> bool:
        reply = await self._command(cmd)
        if not reply.get('ok'):
            log.info("MusicKit %s failed: %s (%s)", cmd,
                     reply.get('error'), reply.get('code'))
        return bool(reply.get('ok'))

    async def pause(self) -> bool:
        return await self._simple('pause')

    async def resume(self) -> bool:
        return await self._simple('resume')

    async def next_track(self) -> bool:
        return await self._simple('next')

    async def prev_track(self) -> bool:
        return await self._simple('prev')

    async def stop_playback(self) -> bool:
        if not self.ready:
            return True
        return await self._simple('stop')

    def position(self) -> tuple[int, int] | None:
        """(position_ms, duration_ms) now, from the page's last report."""
        if not self._time or not self._time[1]:
            return None
        pos, dur, stamp = self._time
        if self.state == 'playing':
            pos += int((time.monotonic() - stamp) * 1000)
        return min(pos, dur), dur
