#!/usr/bin/env python3
"""
BeoSound 5c Local Player (beo-player-local)

Three backends:
  - mpv: plays URL streams (USB, CD, Plex, News)
  - go-librespot: plays Spotify URIs via the Spotify Connect protocol
  - MusicKit: plays Apple Music links in a Chromium of its own, the only
    client on Linux that can decrypt them (see lib/musickit.py)

Sources use the standard player HTTP API (POST /player/play, etc.) —
no source code changes needed. Dispatch is based on what's passed:
  - play(uri=...) → go-librespot (Spotify share URLs / URIs)
                    or MusicKit (music.apple.com links)
  - play(url=...) → mpv (stream URLs)

For mpv, sources pre-broadcast their own metadata. For go-librespot and
MusicKit, this player listens to the backend's events and broadcasts
metadata via the router (same pattern as the Sonos player).
"""

import asyncio
import json
import logging
import os
import subprocess
import sys
import time

import aiohttp

# Ensure services/ is on the path for sibling imports
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib.endpoints import router_url
from lib.player_base import PlayerBase
from lib.librespot import LibrespotClient, share_url_to_uri
from lib.musickit import MusicKitBackend, build_queue, unavailable_reason
from lib.timings import USER_ACTION_HORIZON

IPC_SOCKET = '/tmp/beo-player-local.sock'

ROUTER_STATUS_URL = router_url("/router/status")
# How long to watch for the router to switch source after an Apple Music
# start, and how often to look. The router gives the old source 3 s to stop.
SOURCE_SWITCH_WAIT = 5.0
SOURCE_SWITCH_POLL = 0.2

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger('beo-player-local')


def _apple_music_session() -> dict | None:
    """The Apple Music login, for the MusicKit host page. None if not set up.

    Read from disk on every call rather than cached, so connecting the
    account or a renewed developer token is picked up without a restart.
    Same order as sources/apple_music/apple_music_auth.py: the owner's own
    developer token from the environment wins over the stored one.
    """
    from sources.apple_music.apple_music_tokens import load_dev_token, load_tokens
    tokens = load_tokens() or {}
    developer = (os.environ.get('APPLE_MUSIC_DEV_TOKEN', '').strip()
                 or load_dev_token())
    if not developer or not tokens.get('user_token'):
        return None
    return {
        'developer_token': developer,
        'user_token': tokens['user_token'],
        'storefront': tokens.get('storefront') or 'us',
    }


class LocalPlayer(PlayerBase):
    """Local player service with mpv + go-librespot backends."""

    id = "local"
    name = "Local"
    port = 8766

    def __init__(self):
        super().__init__()
        # mpv backend
        self._process: subprocess.Popen | None = None
        self._watcher_task: asyncio.Task | None = None
        # go-librespot backend
        self._librespot = LibrespotClient(on_event=self._on_librespot_event,
                                          on_connect=self._reconcile_librespot)
        # MusicKit backend (Apple Music). Its browser starts with the first
        # Apple Music track and closes again when idle.
        self._musickit = MusicKitBackend(self.port, _apple_music_session,
                                         self._on_musickit_event)
        # Which backend is currently active: "mpv", "librespot", "musickit",
        # or None
        self._active_backend: str | None = None
        self._stop_time: float = 0  # monotonic time of last explicit stop
        self._reconcile_task: asyncio.Task | None = None
        self._current_url: str | None = None  # URL mpv was started with

    @property
    def _librespot_available(self) -> bool:
        return self._librespot.connected

    async def _quiet_other_backends(self, keep: str):
        """Silence every backend except the one about to play.

        Each of them writes into the same sink, so two at once is two
        programmes mixed together.
        """
        if keep != 'librespot' and self._active_backend == 'librespot':
            await self._librespot.pause()
        if keep != 'musickit' and self._active_backend == 'musickit':
            # Stop rather than pause: nothing is going to resume it, and
            # only a stopped backend lets its idle browser be closed.
            await self._musickit.stop_playback()
        # mpv is one process per stream, so even a new mpv replaces the old.
        await self._kill_mpv()

    # ── PlayerBase abstract methods ──

    async def play(self, uri=None, url=None, track_uri=None, meta=None,
                   radio=False, track_uris=None) -> bool:
        if uri:
            # Spotify share URL or native URI → go-librespot
            spotify_uri = share_url_to_uri(uri)
            if spotify_uri:
                if not self._librespot_available:
                    logger.warning("Spotify URI but go-librespot not available: %s", uri)
                    return False
                # Stop mpv or Apple Music if either was playing
                await self._quiet_other_backends('librespot')

                skip_to = track_uri if track_uri else None
                ok = await self._librespot.play(spotify_uri, skip_to_uri=skip_to)
                if ok:
                    self._active_backend = 'librespot'
                    self._current_playback_state = 'playing'
                    logger.info("Playing via go-librespot: %s", spotify_uri)
                    return True
                logger.error("go-librespot play failed for %s", spotify_uri)
                return False

            if "music.apple.com" in uri:
                return await self._play_apple_music(uri, track_uri, track_uris)

            # Anything else: the local player has no DRM-capable client for
            # it. Sonos / BlueSound handle Tidal natively.
            service = "Tidal" if "tidal.com" in uri else "this service"
            logger.warning(
                "Local player cannot play %s (DRM-protected stream). "
                "Locally only Spotify (go-librespot) and Apple Music "
                "(MusicKit) are supported; Tidal requires a Sonos or "
                "BlueSound player. URI: %s",
                service, uri)
            return False

        if url:
            # Stop go-librespot or Apple Music if either was active, and
            # kill any existing mpv
            await self._quiet_other_backends('mpv')

            try:
                env = os.environ.copy()
                env.setdefault('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')
                self._process = subprocess.Popen([
                    'mpv', '--ao=pulse', url,
                    '--no-video', '--no-terminal',
                    f'--input-ipc-server={IPC_SOCKET}',
                ], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env)
                self._active_backend = 'mpv'
                self._current_playback_state = 'playing'
                self._current_url = url
                self._watcher_task = asyncio.create_task(self._watch_process())
                logger.info("Playing URL via mpv: %s", url)
                return True
            except Exception as e:
                logger.error("mpv play failed: %s", e)
                self._current_playback_state = 'stopped'
                return False

        # No URI/URL — try resume on active backend
        return await self.resume()

    async def _play_apple_music(self, uri, track_uri, track_uris) -> bool:
        reason = unavailable_reason()
        if reason:
            logger.warning(
                "Local player cannot play Apple Music: %s. Without it, "
                "Apple Music needs a Sonos or BlueSound player. URI: %s",
                reason, uri)
            return False
        queue = build_queue(uri, track_uri, track_uris)
        if not queue:
            logger.warning("Not an Apple Music link the local player can "
                           "play: %s", uri)
            return False
        # Browser up, logged in, able to decrypt — before touching whatever
        # is playing now, so a start that cannot work changes nothing.
        if not await self._musickit.prepare():
            return False
        active_before = await self._router_active_source()
        await self._quiet_other_backends('musickit')
        # Claim the audio before play(), not after: MusicKit announces the
        # first track while play() is still being awaited, and an event from
        # a backend that is not the active one is dropped as a late echo.
        # Set afterwards, the first track played with no title or artwork.
        self._active_backend = 'musickit'
        if not await self._musickit.play(queue):
            # The other backends are already quiet, so nothing plays now.
            self._active_backend = None
            self._current_playback_state = 'stopped'
            return False
        self._current_playback_state = 'playing'
        logger.info("Playing via MusicKit: %s",
                    f"{len(queue['songs'])} songs" if 'songs' in queue else uri)
        if active_before is not None:
            self._spawn(self._announce_after_source_switch(active_before),
                        name="musickit_announce")
        return True

    async def _router_active_source(self) -> str | None:
        """The router's active source id, '' for none, None if it did not say."""
        if not self._session_ready():
            return None
        try:
            async with self._http_session.get(
                ROUTER_STATUS_URL, timeout=aiohttp.ClientTimeout(total=2),
            ) as resp:
                if resp.status != 200:
                    return None
                return (await resp.json()).get("active_source") or ""
        except Exception as e:
            logger.debug("Router status failed: %s", e)
            return None

    async def _announce_after_source_switch(self, active_before: str):
        """Say the first track again once the source that started it is active.

        A source registers as playing only after play() has returned, and the
        router clears the previous source's metadata as it switches, expecting
        the player to push the track right after. MusicKit announces the
        first track while play() is still pending, so before the switch: it
        was wiped, and the PLAYING view showed a running clock and nothing
        else. go-librespot does not have the problem only because its
        metadata event happens to arrive later.

        This waits for the router's active source to actually change, not for
        a guessed delay. If it never does, the same source started another
        track, nothing was cleared, and there is nothing to repeat.
        """
        deadline = time.monotonic() + SOURCE_SWITCH_WAIT
        while time.monotonic() < deadline:
            await asyncio.sleep(SOURCE_SWITCH_POLL)
            active = await self._router_active_source()
            if active and active != active_before:
                break
        else:
            return
        if self._active_backend == 'musickit' and self._musickit.track:
            await self._on_musickit_event('track', self._musickit.track)

    async def pause(self) -> bool:
        if self._active_backend == 'musickit':
            ok = await self._musickit.pause()
            if ok:
                self._current_playback_state = 'paused'
                logger.info("Paused (MusicKit)")
            return ok

        if self._active_backend == 'librespot':
            ok = await self._librespot.pause()
            if ok:
                self._current_playback_state = 'paused'
                logger.info("Paused (librespot)")
            return ok

        if self._process and self._process.poll() is None:
            ok = await self._mpv_ipc('set_property', 'pause', True)
            if ok:
                self._current_playback_state = 'paused'
                logger.info("Paused (mpv)")
            return ok
        return False

    async def resume(self) -> bool:
        if self._active_backend == 'musickit':
            ok = await self._musickit.resume()
            if ok:
                self._current_playback_state = 'playing'
                logger.info("Resumed (MusicKit)")
            return ok

        if self._active_backend == 'librespot':
            ok = await self._librespot.resume()
            if ok:
                self._current_playback_state = 'playing'
                logger.info("Resumed (librespot)")
            return ok

        if self._process and self._process.poll() is None:
            ok = await self._mpv_ipc('set_property', 'pause', False)
            if ok:
                self._current_playback_state = 'playing'
                logger.info("Resumed (mpv)")
            return ok
        return False

    async def next_track(self) -> bool:
        if self._active_backend == 'musickit':
            return await self._musickit.next_track()
        if self._active_backend == 'librespot':
            return await self._librespot.next_track()
        # mpv: sources manage their own track lists
        return False

    async def prev_track(self) -> bool:
        if self._active_backend == 'musickit':
            return await self._musickit.prev_track()
        if self._active_backend == 'librespot':
            return await self._librespot.prev_track()
        return False

    async def stop(self) -> bool:
        self._stop_time = time.monotonic()
        if self._active_backend == 'librespot':
            await self._librespot.stop_playback()
        if self._active_backend == 'musickit':
            await self._musickit.stop_playback()
        await self._kill_mpv()
        self._current_playback_state = 'stopped'
        self._active_backend = None
        logger.info("Stopped")
        return True

    async def set_shuffle(self, enabled: bool) -> bool:
        if not self._librespot_available or self._active_backend != 'librespot':
            logger.info("set_shuffle: librespot not active")
            return False
        ok = await self._librespot.set_shuffle(enabled)
        if ok:
            logger.info("Shuffle %s", "on" if enabled else "off")
        return ok

    async def play_track_radio(self, track_uri) -> bool:
        """Start Spotify track radio seeded by *track_uri* via go-librespot.

        Passes the ``spotify:station:track:<id>`` context URI to librespot;
        go-librespot resolves it through Spotify's recommender just like
        any other context.
        """
        if not track_uri or "spotify:track:" not in track_uri:
            logger.warning("play_track_radio: invalid track_uri %r", track_uri)
            return False
        if not self._librespot_available:
            logger.warning("play_track_radio: go-librespot not available")
            return False
        track_id = track_uri.split(":")[-1]
        station_uri = f"spotify:station:track:{track_id}"
        await self._kill_mpv()
        ok = await self._librespot.play(station_uri)
        if ok:
            self._active_backend = 'librespot'
            self._current_playback_state = 'playing'
            logger.info("Playing Spotify track radio seeded by %s", track_id[:12])
            return True
        logger.error("go-librespot rejected station URI %s", station_uri)
        return False

    async def get_capabilities(self) -> list:
        caps = ["url_stream"]
        if self._librespot_available:
            caps.insert(0, "spotify")
            caps.append("spotify_track_radio")
        if unavailable_reason() is None:
            # MusicKit is signed in as the owner, so it also plays the
            # songs that are only in their library and not in the catalogue.
            caps += ["apple_music", "apple_music_library"]
        return caps

    async def get_track_uri(self) -> str:
        if self._active_backend == 'musickit':
            return self._musickit.track.get('url', '')
        if self._active_backend == 'librespot':
            status = await self._librespot.status()
            if status and status.get('track'):
                return status['track'].get('uri', '')
        if (self._active_backend == 'mpv' and self._process
                and self._process.poll() is None):
            # The URL mpv was started with — lets sources verify that what
            # they believe is playing is actually what the player runs
            return self._current_url or ''
        return ''

    async def get_spotify_status(self) -> dict:
        authenticated = await self._librespot.is_authenticated() if self._librespot_available else False
        return {
            "available": self._librespot_available,
            "authenticated": authenticated,
        }

    async def get_status(self) -> dict:
        base = await super().get_status()
        base["state"] = self._current_playback_state or "stopped"
        base["active_backend"] = self._active_backend
        base["mpv_running"] = self._process is not None and self._process.poll() is None
        base["librespot_available"] = self._librespot_available
        base["musickit_unavailable"] = unavailable_reason()
        base["musickit_ready"] = self._musickit.ready
        return base

    # ── PlayerBase hooks ──

    async def on_start(self):
        # Kill any orphaned mpv from a previous crash/restart
        try:
            result = subprocess.run(
                ['pkill', '-f', f'--input-ipc-server={IPC_SOCKET}'],
                capture_output=True)
            if result.returncode == 0:
                logger.info("Killed orphaned mpv process(es)")
        except Exception:
            pass

        # Start librespot client — systemd ExecStartPost guarantees
        # go-librespot is listening before this service starts.
        # The event stream handles runtime reconnection if it restarts.
        await self._librespot.start()
        logger.info("Local player ready (mpv + go-librespot backends)")

        reason = unavailable_reason()
        if reason:
            logger.info("Apple Music playback off: %s", reason)
        else:
            logger.info("Apple Music playback available (MusicKit backend)")

    async def on_stop(self):
        await self._kill_mpv()
        await self._librespot.stop()
        await self._musickit.stop()

    def add_routes(self, app):
        super().add_routes(app)
        self._musickit.add_routes(app)

    # ── MusicKit event handling ──

    async def _on_musickit_event(self, kind: str, data: dict):
        """Events from the MusicKit host page (see lib/musickit.py)."""
        if kind == 'gone':
            # The browser died, taking the music with it.
            if self._active_backend == 'musickit':
                self._active_backend = None
                self._current_playback_state = 'stopped'
                logger.warning("Apple Music stopped: its browser exited")
            return
        if self._active_backend != 'musickit':
            return  # another backend owns the audio; this is a late echo

        if kind == 'track':
            media_data = {
                'title': data.get('title', ''),
                'artist': data.get('artist', ''),
                'album': data.get('album', ''),
                'artwork': data.get('artwork', ''),
                'duration': data.get('duration_ms', 0),
                'position': 0,
                'state': 'playing',
            }
            # Fetch and embed artwork as base64 (same as librespot and Sonos)
            if data.get('artwork'):
                art = await self.fetch_artwork(data['artwork'])
                if art:
                    media_data['artwork'] = f"data:image/jpeg;base64,{art['base64']}"
            await self.broadcast_media_update(media_data, reason='track_change')
            logger.info("MusicKit track: %s — %s",
                        media_data['artist'], media_data['title'])
        elif kind == 'state':
            # 'stopped' also covers the end of the queue.
            self._current_playback_state = data.get('state') or 'stopped'
        elif kind == 'error':
            # A playback error ends the track; MusicKit reports the state
            # change itself, so there is nothing to correct here.
            logger.warning("Apple Music playback error: %s (%s)",
                           data.get('message'), data.get('code'))

    # ── go-librespot event handling ──

    def _recently_stopped(self, cooldown=5.0) -> bool:
        """True if stop() was called within the last `cooldown` seconds."""
        return self._stop_time and time.monotonic() - self._stop_time < cooldown

    async def _on_librespot_event(self, event_type: str, data: dict):
        """Handle events from go-librespot's WebSocket stream."""

        if event_type == 'metadata':
            # Ignore track events after explicit stop (go-librespot only pauses,
            # so it may auto-advance and fire metadata for the next track) —
            # but accept them when NO backend is active: on an external
            # Spotify Connect start (phone → go-librespot) the 'metadata'
            # event arrives BEFORE 'playing' sets the backend, and dropping
            # it leaves the playing view empty until the next track.
            if self._active_backend not in (None, 'librespot'):
                return  # mpv owns audio — librespot events are advance noise
            if self._active_backend is None and self._recently_stopped():
                # Post-stop auto-advance noise, not an external start — but
                # reconcile after the cooldown: if playback was genuinely
                # restarted (e.g. from the Spotify app during the cooldown),
                # the gate would otherwise stay closed and drop metadata forever
                self._schedule_reconcile()
                return
            await self._broadcast_librespot_track(data)

        elif event_type == 'playing':
            # Ignore play events right after explicit stop — go-librespot
            # may briefly resume/advance before the pause takes effect.
            # Reconcile after the cooldown: if it is STILL playing then, it
            # was a real (re)start and reality wins over our 'stopped' belief.
            if self._recently_stopped():
                self._schedule_reconcile()
                return
            was_stopped = self._current_playback_state in ('stopped', None)
            # Someone started Spotify from their phone while Apple Music
            # was playing: the newer choice wins, as it does between sources.
            if self._active_backend == 'musickit':
                await self._musickit.stop_playback()
            self._current_playback_state = 'playing'
            self._active_backend = 'librespot'
            if was_stopped:
                await self.trigger_wake()
                await self.trigger_output_on()
            # Detect external control (someone started from Spotify app)
            play_origin = data.get('play_origin', '')
            if play_origin and play_origin != 'go-librespot':
                if self.seconds_since_command() > USER_ACTION_HORIZON:
                    logger.info("External Spotify control detected (origin=%s)",
                                play_origin)
                    await self.notify_router_playback_override(force=True)

        elif event_type == 'paused':
            # Only update state if librespot is the active backend —
            # avoids overwriting 'stopped' set by stop() with 'paused'
            # (go-librespot sends 'paused' because stop is implemented as pause)
            if self._active_backend == 'librespot':
                self._current_playback_state = 'paused'

        elif event_type == 'stopped':
            # Not while Apple Music plays: go-librespot was paused to make
            # way for it, and its own state says nothing about the audio.
            if self._active_backend != 'musickit':
                self._current_playback_state = 'stopped'

        elif event_type == 'inactive':
            if self._active_backend == 'musickit':
                return  # Spotify moved elsewhere; Apple Music still plays here
            # Playback transferred away from this device
            self._current_playback_state = 'stopped'
            self._active_backend = None
            logger.info("go-librespot became inactive (playback transferred away)")
            await self.notify_router_playback_override(force=True)

    async def _broadcast_librespot_track(self, data: dict):
        """Broadcast a librespot track (metadata-event or /status 'track' shape)."""
        artists = data.get('artist_names', [])
        media_data = {
            'title': data.get('name', ''),
            'artist': ', '.join(artists) if artists else '',
            'album': data.get('album_name', ''),
            'artwork': data.get('album_cover_url', ''),
            'duration': data.get('duration', 0),
            'position': data.get('position', 0),
            'state': 'playing',
        }
        # Fetch and embed artwork as base64 (same as Sonos player)
        artwork_url = data.get('album_cover_url')
        if artwork_url:
            art = await self.fetch_artwork(artwork_url)
            if art:
                media_data['artwork'] = f"data:image/jpeg;base64,{art['base64']}"
        await self.broadcast_media_update(media_data, reason='track_change')
        logger.info("Librespot track: %s — %s",
                    media_data['artist'], media_data['title'])

    # ── librespot state reconciliation ──
    #
    # Events are the fast path, but they can be dropped (stop cooldown,
    # backend gate) or missed entirely (WS outage). Reconciliation queries
    # /status — go-librespot's actual state is the truth and always wins.

    def _schedule_reconcile(self):
        if self._reconcile_task and not self._reconcile_task.done():
            return
        self._reconcile_task = self._spawn(self._delayed_reconcile(),
                                           name="librespot_reconcile")

    async def _delayed_reconcile(self):
        # Wait out the stop cooldown (plus settle margin) so we don't adopt
        # a 'playing' that the in-flight stop is about to turn into a pause
        while self._recently_stopped():
            await asyncio.sleep(1.0)
        await asyncio.sleep(0.5)
        await self._reconcile_librespot()

    async def _reconcile_librespot(self):
        """Adopt go-librespot's actual state when our belief may be stale."""
        if self._recently_stopped():
            self._schedule_reconcile()
            return
        if self._active_backend in ('mpv', 'musickit'):
            return  # another backend owns audio; librespot is paused by design
        try:
            status = await self._librespot.status()
        except Exception as e:
            logger.debug("Reconcile: status fetch failed: %s", e)
            return
        if not status:
            return
        track = status.get('track') or {}
        playing = bool(track) and not status.get('stopped') and not status.get('paused')

        if playing:
            if (self._active_backend != 'librespot'
                    or self._current_playback_state != 'playing'):
                logger.info("Reconcile: go-librespot is playing (%s) — adopting",
                            track.get('name', ''))
                was_stopped = self._current_playback_state in ('stopped', None)
                self._active_backend = 'librespot'
                self._current_playback_state = 'playing'
                if was_stopped:
                    await self.trigger_wake()
                    await self.trigger_output_on()
                if self.seconds_since_command() > USER_ACTION_HORIZON:
                    await self.notify_router_playback_override(force=True)
                await self._broadcast_librespot_track(track)
        elif (self._active_backend == 'librespot'
                and self._current_playback_state == 'playing'):
            actual = 'paused' if status.get('paused') else 'stopped'
            logger.info("Reconcile: go-librespot is %s — correcting state", actual)
            self._current_playback_state = actual

    # ── mpv management ──

    async def _kill_mpv(self):
        """Terminate any running mpv process."""
        if self._watcher_task:
            self._watcher_task.cancel()
            try:
                await self._watcher_task
            except (asyncio.CancelledError, Exception):
                pass
            self._watcher_task = None

        if self._process:
            self._process.terminate()
            try:
                await asyncio.get_running_loop().run_in_executor(
                    None, self._process.wait, 2)
            except subprocess.TimeoutExpired:
                self._process.kill()
            self._process = None
        self._current_url = None

    async def _watch_process(self):
        """Watch for mpv process exit."""
        try:
            start = asyncio.get_event_loop().time()
            while self._process and self._process.poll() is None:
                await asyncio.sleep(0.25)
            if self._current_playback_state == 'playing':
                elapsed = asyncio.get_event_loop().time() - start
                self._current_playback_state = 'stopped'
                # Log stderr if mpv died quickly (likely a playback error)
                if elapsed < 5.0 and self._process and self._process.stderr:
                    try:
                        err = self._process.stderr.read(2000)
                        if err:
                            logger.warning("mpv exited after %.1fs, stderr: %s",
                                           elapsed, err.decode(errors='replace').strip())
                    except Exception:
                        pass
                self._process = None
                logger.info("mpv process ended (after %.1fs)", elapsed)
        except asyncio.CancelledError:
            pass

    async def _mpv_ipc(self, *args) -> bool:
        """Send a command to mpv via IPC socket."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._mpv_ipc_sync, *args)

    def _mpv_ipc_sync(self, *args) -> bool:
        import socket as sock
        s = sock.socket(sock.AF_UNIX, sock.SOCK_STREAM)
        s.settimeout(2)
        try:
            s.connect(IPC_SOCKET)
            cmd = json.dumps({'command': list(args)}) + '\n'
            s.sendall(cmd.encode())
            return True
        except Exception as e:
            logger.error("mpv IPC error: %s", e)
            return False
        finally:
            s.close()

    async def _mpv_ipc_get(self, prop):
        """Read one mpv property. None if mpv is not there or will not say.

        _mpv_ipc() above sends and forgets, which is all a set_property
        needs; a get has to read the reply back off the same socket.
        """
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._mpv_ipc_get_sync, prop)

    def _mpv_ipc_get_sync(self, prop):
        import socket as sock
        s = sock.socket(sock.AF_UNIX, sock.SOCK_STREAM)
        s.settimeout(2)
        try:
            s.connect(IPC_SOCKET)
            s.sendall((json.dumps({'command': ['get_property', prop]}) + '\n').encode())
            buf = b''
            # mpv pushes its own events down this socket, so the reply is
            # not necessarily the first line back. Only replies carry an
            # 'error' key, so read lines until one does, or until the
            # socket timeout gives up.
            while True:
                chunk = s.recv(4096)
                if not chunk:
                    return None
                buf += chunk
                while b'\n' in buf:
                    line, buf = buf.split(b'\n', 1)
                    if not line.strip():
                        continue
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    if 'error' in msg:
                        return msg.get('data') if msg['error'] == 'success' else None
        except Exception as e:
            logger.debug("mpv IPC get %s failed: %s", prop, e)
            return None
        finally:
            s.close()

    async def get_position(self):
        """Ask whichever backend currently owns the audio.

        Both of them know; neither of them volunteers it. go-librespot
        reports milliseconds in /status, mpv reports seconds over its IPC
        socket, and the media broadcast carries neither — its "position" is
        whatever the track-change event held, which is to say roughly zero,
        for the whole track.
        """
        if self._active_backend == 'musickit':
            return self._musickit.position()

        if self._active_backend == 'mpv':
            pos = await self._mpv_ipc_get('time-pos')
            dur = await self._mpv_ipc_get('duration')
            if pos is None or not dur:
                return None
            return int(float(pos) * 1000), int(float(dur) * 1000)

        try:
            status = await self._librespot.status()
        except Exception as e:
            logger.debug("Position: librespot status failed: %s", e)
            return None
        track = (status or {}).get('track') or {}
        pos, dur = track.get('position'), track.get('duration')
        if pos is None or not dur:
            return None
        return int(pos), int(dur)

    async def fade_volume(self, target: float, duration: float = 0.5):
        """Smoothly fade mpv volume to target (0-100) over duration seconds."""
        if self._active_backend != 'mpv' or not self._process or self._process.poll() is not None:
            return
        steps = 10
        step_delay = duration / steps
        current = getattr(self, '_mpv_volume', 100.0)
        for i in range(1, steps + 1):
            vol = current + (target - current) * (i / steps)
            await self._mpv_ipc('set_property', 'volume', vol)
            await asyncio.sleep(step_delay)
        self._mpv_volume = target


async def main():
    player = LocalPlayer()
    await player.run()


if __name__ == "__main__":
    asyncio.run(main())
