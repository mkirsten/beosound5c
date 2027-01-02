#!/usr/bin/env python3
"""
BeoSound 5c Apple Music Source (beo-source-apple-music)

Provides Apple Music playback via MusicKit JS auth and the Apple Music API.
Plays on the configured player service (Sonos, BlueSound, etc.) via its
HTTP API — SoCo ShareLink natively supports Apple Music URLs.

Port: 8774
"""

import asyncio
import json
import logging
import os
import re
import ssl
import sys
import time
from datetime import datetime, timedelta

from aiohttp import web

# Shared library (services/) — must come first so ``lib`` is importable
# by sibling modules that now import from it (e.g. apple_music_tokens).
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
# Sibling imports (this directory)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from apple_music_auth import AppleMusicAuth, developer_token_source
from apple_music_tokens import load_tokens, save_tokens, delete_tokens

from lib.config import cfg
from lib.source_base import SourceBase
from lib.digit_playlists import DigitPlaylistMixin

logging.basicConfig(level=logging.INFO, format='[%(levelname)s] %(message)s')
log = logging.getLogger('beo-source-apple-music')

# Configuration
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
PLAYLISTS_FILE = os.path.join(
    os.getenv('BS5C_BASE_PATH', PROJECT_ROOT),
    'web', 'json', 'apple_music_playlists.json')
DIGIT_PLAYLISTS_FILE = os.path.join(
    os.getenv('BS5C_BASE_PATH', PROJECT_ROOT),
    'web', 'json', 'apple_music_digit_playlists.json')

POLL_INTERVAL = 3
PLAYLIST_REFRESH_COOLDOWN = 5 * 60
NIGHTLY_REFRESH_HOUR = 2
FETCH_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fetch.py')

SSL_PORT = 8775
SSL_CERT = os.path.join(os.getenv('BS5C_CONFIG_DIR', '/etc/beosound5c'), 'ssl', 'cert.pem')
SSL_KEY = os.path.join(os.getenv('BS5C_CONFIG_DIR', '/etc/beosound5c'), 'ssl', 'key.pem')


def _get_local_ip():
    """Get the local IP address."""
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('8.8.8.8', 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return '127.0.0.1'


# A catalog song link Sonos can queue. Library songs that aren't in the
# Apple Music catalog have no URL, or one built from their library ID
# (i.xxxx) that Sonos's share-link parser rejects.
_CATALOG_SONG_RE = re.compile(r'https://music\.apple\.com/\w+/song/[^/]+/\d+$')
# The library-ID form of the same link. The local player's MusicKit backend
# plays these: it is signed in as the owner, and the library is theirs.
_LIBRARY_SONG_RE = re.compile(r'https://music\.apple\.com/\w+/song/[^/]+/i\.[A-Za-z0-9]+$')


def _queueable(track: dict, library: bool = False) -> bool:
    """Can the player take this track? ``library`` is True for a player that
    announced the ``apple_music_library`` capability."""
    url = track.get('url') or ''
    return bool(_CATALOG_SONG_RE.match(url)
                or (library and _LIBRARY_SONG_RE.match(url)))


class AppleMusicService(DigitPlaylistMixin, SourceBase):
    """Main Apple Music source service."""

    id = "apple_music"
    name = "Apple Music"
    port = 8774
    # DigitPlaylistMixin reads this off the class — without it, digit
    # playlists silently no-op (AttributeError swallowed in the mixin).
    DIGIT_PLAYLISTS_FILE = DIGIT_PLAYLISTS_FILE
    action_map = {
        "play": "play",
        "pause": "pause",
        "go": "toggle",
        "next": "next",
        "prev": "prev",
        "right": "next",
        "left": "prev",
        "up": "next",
        "down": "prev",
        "stop": "stop",
        "0": "digit", "1": "digit", "2": "digit",
        "3": "digit", "4": "digit", "5": "digit",
        "6": "digit", "7": "digit", "8": "digit",
        "9": "digit",
    }

    def __init__(self):
        super().__init__()
        self.auth = AppleMusicAuth()
        self.playlists = []
        self.state = "stopped"
        self.now_playing = None
        self._poll_task = None
        self._refresh_task = None
        self._nightly_task = None
        self._fetching_playlists = False
        self._last_refresh = 0
        self._last_refresh_wall = None
        self._last_refresh_duration = None

    async def on_start(self):
        # Self-heal the developer token before anything needs it (setup page,
        # playlist refresh). Off the loop — it may hit music.apple.com.
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self.auth.ensure_fresh_developer_token)

        has_creds = self.auth.load()

        if has_creds:
            self._load_playlists()
            self._detect_player()

            player_type = cfg("player", "type", default="local")
            caps = await self.player_capabilities()
            if player_type != "sonos" and "apple_music" not in (caps or []):
                # Apple Music streams are DRM-protected: only a player that
                # can start Apple Music itself from a link can play them —
                # Sonos (ShareLink), or the local player when it has
                # Chromium's Widevine (lib/musickit.py). Browsing still works.
                log.warning(
                    "The configured '%s' player can't play Apple Music. "
                    "Playback will fail. A local player needs "
                    "libwidevinecdm0 installed; otherwise use Sonos.",
                    player_type)

            # Songs that exist only in the owner's library, not in the
            # catalogue, can be a large part of a collection. Only a player
            # that says it can play them gets them queued.
            self._plays_library_songs = "apple_music_library" in (caps or [])
            if caps:
                log.info("Player service available — using player API")
            else:
                log.warning("No player service available")
        else:
            log.info("No Apple Music credentials — waiting for setup via /setup")

        # Always register so APPLE MUSIC appears in menu
        await self.register("available")

        # Start HTTPS site (MusicKit JS requires HTTPS origin)
        if os.path.isfile(SSL_CERT) and os.path.isfile(SSL_KEY):
            try:
                ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ssl_ctx.load_cert_chain(SSL_CERT, SSL_KEY)
                ssl_site = web.TCPSite(self._runner, "0.0.0.0", SSL_PORT, ssl_context=ssl_ctx)
                await ssl_site.start()
                log.info("HTTPS API on port %d (for MusicKit JS)", SSL_PORT)
            except Exception as e:
                log.warning("Could not start HTTPS site: %s", e)
        else:
            log.info("No SSL cert found — HTTPS setup page not available")

        log.info("Apple Music source ready (%s)",
                 "player service" if has_creds else "awaiting setup")

        if self.auth.is_configured:
            self._refresh_task = asyncio.create_task(
                self._delayed_refresh(delay=10))
            self._nightly_task = asyncio.create_task(
                self._nightly_refresh_loop())

    async def on_stop(self):
        for task in (self._poll_task, self._refresh_task, self._nightly_task):
            if task:
                task.cancel()
                try:
                    await task
                except Exception:
                    pass
        await self.register("gone")

    def _load_playlists(self):
        """Load playlists from the pre-fetched JSON file."""
        try:
            with open(PLAYLISTS_FILE) as f:
                self.playlists = json.load(f)
            log.info("Loaded %d playlists from disk", len(self.playlists))
        except (FileNotFoundError, json.JSONDecodeError) as e:
            log.warning("Could not load playlists: %s", e)
            self.playlists = []
        self._reload_digit_playlists()

    # -- SourceBase hooks --

    def add_routes(self, app):
        app.router.add_get('/playlists', self._handle_playlists)
        app.router.add_get('/setup', self._handle_setup)
        app.router.add_get('/developer-token', self._handle_developer_token)
        app.router.add_post('/developer-token', self._handle_set_developer_token)
        app.router.add_post('/callback', self._handle_callback)
        app.router.add_post('/logout', self._handle_logout)

    async def handle_status(self) -> dict:
        return {
            'state': self.state,
            'now_playing': self.now_playing,
            'playlist_count': len(self.playlists),
            'has_credentials': self.auth.is_configured,
            'needs_reauth': self.auth.revoked,
            'developer_token_expired': not self.auth.developer_token_valid,
            'developer_token_source': developer_token_source(),
            'last_refresh': self._last_refresh_wall.isoformat() if self._last_refresh_wall else None,
            'last_refresh_duration': self._last_refresh_duration,
            'digit_playlists': self._get_digit_names(),
            'fetching': self._fetching_playlists,
        }

    async def handle_resync(self) -> dict:
        if self.auth.is_configured:
            state = self.state if self.state in ('playing', 'paused') else 'available'
            await self.register(state)
            await self._resync_media()
            return {'status': 'ok', 'resynced': True}
        return {'status': 'ok', 'resynced': False}

    async def activate_playback(self):
        """Resume or start playback on source button press.
        Checks if the player still has our content before deciding to
        resume (preserves queue position) or re-queue."""
        track_uri = await self.player_track_uri()
        # Sonos reports Apple Music content as x-sonos-http:song%3a…?sid=204 —
        # no "apple" substring, so match the service id as well
        if track_uri and ("apple" in track_uri.lower() or "sid=204" in track_uri):
            log.info("Activate: player has Apple Music content, resuming")
            await self.player_resume()
            self.state = "playing"
            self._start_polling()
        elif self.playlists:
            log.info("Activate: player taken over, re-queuing playlist")
            await self._play_playlist(self.playlists[0]['id'])

    async def handle_command(self, cmd, data) -> dict:
        if cmd == 'digit':
            digit = data.get('action', '0')
            playlist = self._get_digit_playlist(digit)
            if playlist:
                log.info("Digit %s -> playlist %s", digit, playlist.get('id'))
                await self._play_playlist(playlist['id'])
            else:
                log.info("No playlist mapped to digit %s", digit)

        elif cmd == 'play_playlist':
            playlist_id = data.get('playlist_id', '')
            track_index = data.get('track_index')
            await self._play_playlist(playlist_id, track_index)

        elif cmd == 'play_track':
            url = data.get('url', '')
            await self._play_track(url)

        elif cmd == 'toggle':
            await self._toggle()

        elif cmd == 'play':
            await self._resume()

        elif cmd == 'pause':
            await self._pause()

        elif cmd == 'next':
            await self._next()

        elif cmd == 'prev':
            await self._prev()

        elif cmd == 'stop':
            await self._stop()

        elif cmd == 'refresh_playlists':
            await self._refresh_playlists()

        elif cmd == 'logout':
            await self._logout()

        else:
            return {'status': 'error', 'message': f'Unknown: {cmd}'}

        return {'state': self.state}

    # -- Playback control --

    async def _play_playlist(self, playlist_id, track_index=None):
        """Play a playlist, from the chosen track if one was picked.

        A catalog playlist with no track chosen goes to the player as one
        link. Otherwise (a track was picked, or it's a library playlist with
        no catalog link) every track is queued individually, so next/prev
        work and playback carries on past the first song.
        """
        pl = next((p for p in self.playlists if p.get('id') == playlist_id), None)
        if not pl:
            log.warning("Unknown playlist %s — cannot play", playlist_id)
            return
        url = pl.get('url')
        tracks = pl.get('tracks', [])
        track_meta = None
        if track_index is not None and 0 <= track_index < len(tracks):
            track_meta = tracks[track_index]

        # Pre-broadcast metadata for instant PLAYING view update
        if track_meta:
            await self.post_media_update(
                title=track_meta.get("name", ""),
                artist=track_meta.get("artist", ""),
                artwork=track_meta.get("image", ""),
                state="playing",
                reason="track_change",
            )
            log.info("Pre-broadcast metadata for %s", track_meta.get("name", "?"))

        if url and track_meta is None:
            log.info("Play playlist %s", playlist_id)
            ok = await self.player_play(uri=url)
        else:
            library = getattr(self, '_plays_library_songs', False)
            queue = [t['url'] for t in tracks if _queueable(t, library)]
            if not queue:
                log.warning("No playable tracks in playlist %s", playlist_id)
                return
            # Start at the chosen track, or the first playable one after it.
            first = 0 if track_index is None else track_index
            start = next((t['url'] for t in tracks[first:]
                          if _queueable(t, library)), queue[0])
            log.info("Play playlist %s from track %s (%d tracks queued)",
                     playlist_id, track_index, len(queue))
            # uri as well, for players that can't take a track queue
            ok = await self.player_play(uri=start, track_uri=start,
                                        track_uris=queue)
        if ok:
            await self._now_playing()
        else:
            log.error("Player service failed to start playlist %s", playlist_id)
            await self._revert_failed_play()

    async def _play_track(self, url):
        """Play a specific track by Apple Music URL."""
        log.info("Play track %s", url)
        ok = await self.player_play(uri=url)
        if ok:
            await self._now_playing()
        else:
            log.error("Player service failed to play track: %s", url)
            await self._revert_failed_play()

    async def _now_playing(self):
        self.state = "playing"
        await self.register("playing", auto_power=True)
        self._start_polling()

    async def _revert_failed_play(self):
        """A play command failed — any optimistic pre-broadcast is now wrong.
        Re-assert what the player actually plays, or deactivate."""
        if not await self.reassert_player_media():
            self.state = "stopped"
            await self.register("available")

    async def _toggle(self):
        if self.state == "playing":
            await self._pause()
        elif self.state == "paused":
            await self._resume()
        elif self.state == "stopped" and self.playlists:
            first = self.playlists[0]
            if first.get('url'):
                await self._play_playlist(first['id'])

    async def _resume(self):
        if await self.player_resume():
            self.state = "playing"
            await self.register("playing", auto_power=True)
            self._start_polling()

    async def _pause(self):
        if await self.player_pause():
            self.state = "paused"
            await self.register("paused")

    async def _next(self):
        if await self.player_next():
            await asyncio.sleep(0.5)
            await self._poll_now_playing()

    async def _prev(self):
        if await self.player_prev():
            await asyncio.sleep(0.5)
            await self._poll_now_playing()

    async def _stop(self):
        await self.player_stop()
        self.state = "stopped"
        self._stop_polling()
        await self.register("available")

    async def _refresh_playlists(self):
        """Re-fetch playlists by running fetch.py."""
        if getattr(self, '_refresh_running', False):
            log.info("Playlist refresh already running — skipping duplicate")
            return
        self._refresh_running = True
        if self.auth.revoked:
            return
        self._fetching_playlists = True
        t0 = time.monotonic()
        try:
            # Re-check before every refresh — on a long-running device the
            # bundled token can lapse between restarts; this self-heals.
            await asyncio.get_running_loop().run_in_executor(
                None, self.auth.ensure_fresh_developer_token)
            developer_token = self.auth.get_developer_token()
            user_token = self.auth.get_user_token()
            if not developer_token:
                log.error("Cannot refresh playlists — no developer token")
                return
            if not user_token:
                log.error("Cannot refresh playlists — no user token")
                return

            log.info("Starting playlist refresh via fetch.py")
            proc = await asyncio.create_subprocess_exec(
                sys.executable, FETCH_SCRIPT,
                '--output', PLAYLISTS_FILE,
                '--developer-token', developer_token,
                '--user-token', user_token,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT)
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=600)
            # Log fetch.py output so pagination progress is visible in journalctl
            for line in stdout.decode().strip().splitlines():
                log.info("fetch: %s", line)
            if proc.returncode == 0:
                self._load_playlists()
                self._last_refresh = time.monotonic()
                self._last_refresh_wall = datetime.now()
                self._last_refresh_duration = round(time.monotonic() - t0, 1)
                log.info("Playlist refresh complete (%d playlists, %.1fs)",
                         len(self.playlists), self._last_refresh_duration)
            elif proc.returncode == 1:
                output = stdout.decode()[-500:]
                if '401' in output:
                    if not self.auth.developer_token_valid:
                        # 401 caused by the EXPIRED DEVELOPER token — do not
                        # tell the user to re-auth; it can't help.
                        log.error("401 from Apple Music: developer token "
                                  "expired and auto-fetch failed — set "
                                  "APPLE_MUSIC_DEV_TOKEN or update BeoSound 5c")
                    else:
                        self.auth.revoked = True
                        log.error("User token expired — re-authentication required")
                elif '403' in output:
                    log.error("Apple Music subscription required (403) — library inaccessible")
                else:
                    log.error("fetch.py failed (rc=%d): %s", proc.returncode, output)
            else:
                log.error("fetch.py failed (rc=%d): %s", proc.returncode, stdout.decode()[-500:])
        except asyncio.TimeoutError:
            # wait_for cancels the communicate() await but does NOT kill the
            # child — an orphan with a full stdout pipe blocks forever and
            # its late JSON write races the next refresh.  Reap it.
            log.error("Playlist refresh timed out — killing fetch subprocess")
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        except Exception as e:
            log.error("Playlist refresh failed: %s", e)
        finally:
            self._fetching_playlists = False
            self._refresh_running = False

    async def _delayed_refresh(self, delay):
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            await self._refresh_playlists()
        except asyncio.CancelledError:
            return

    async def _nightly_refresh_loop(self):
        try:
            while True:
                now = datetime.now()
                target = now.replace(hour=NIGHTLY_REFRESH_HOUR, minute=0, second=0, microsecond=0)
                if target <= now:
                    target += timedelta(days=1)
                delay = (target - now).total_seconds()
                log.info("Next nightly playlist refresh at %s (in %.0fh)",
                         target.strftime('%H:%M'), delay / 3600)
                await asyncio.sleep(delay)
                log.info("Nightly playlist refresh starting")
                await self._refresh_playlists()
        except asyncio.CancelledError:
            return

    def _should_refresh(self):
        return time.monotonic() - self._last_refresh > PLAYLIST_REFRESH_COOLDOWN

    async def _logout(self):
        """Clear Apple Music tokens and playlists."""
        log.info("Logging out of Apple Music")

        if self._refresh_task:
            self._refresh_task.cancel()
            self._refresh_task = None
        if self._nightly_task:
            self._nightly_task.cancel()
            self._nightly_task = None
        if self._poll_task:
            self._poll_task.cancel()
            self._poll_task = None

        self.auth.clear()
        self.playlists = []
        self.state = "stopped"
        self.now_playing = None
        self._fetching_playlists = False

        try:
            path = delete_tokens()
            if path:
                log.info("Deleted token file: %s", path)
        except Exception as e:
            log.warning("Could not delete token file: %s", e)

        try:
            if os.path.exists(PLAYLISTS_FILE):
                os.unlink(PLAYLISTS_FILE)
                log.info("Deleted playlist file: %s", PLAYLISTS_FILE)
        except Exception as e:
            log.warning("Could not delete playlist file: %s", e)

        await self.register("available")
        log.info("Apple Music logged out — ready for new setup")

    # -- Now-playing polling --

    def _start_polling(self):
        if self._poll_task and not self._poll_task.done():
            return
        self._poll_task = asyncio.create_task(self._poll_loop())

    def _stop_polling(self):
        if self._poll_task:
            self._poll_task.cancel()
            self._poll_task = None

    async def _poll_loop(self):
        try:
            while self.state in ("playing", "paused"):
                await self._poll_now_playing()
                await asyncio.sleep(POLL_INTERVAL)
        except asyncio.CancelledError:
            return

    async def _poll_now_playing(self):
        try:
            state = await self.player_state()
            if state == "playing" and self.state != "playing":
                self.state = "playing"
                await self.register("playing")
            elif state != "playing" and self.state == "playing":
                self.state = "paused"
                await self.register("paused")
        except Exception as e:
            log.warning("Player state poll error: %s", e)

    # -- Extra routes --

    def _build_setup_url(self):
        local_ip = _get_local_ip()
        if os.path.isfile(SSL_CERT) and os.path.isfile(SSL_KEY):
            return f'https://{local_ip}:{SSL_PORT}/setup'
        return f'http://{local_ip}:{self.port}/setup'

    async def _handle_playlists(self, request):
        if not self.auth.is_configured:
            return web.json_response({
                'setup_needed': True,
                'setup_url': self._build_setup_url(),
            }, headers=self._cors_headers())
        if self.auth.revoked:
            return web.json_response({
                'needs_reauth': True,
                'setup_url': self._build_setup_url(),
            }, headers=self._cors_headers())
        if self._fetching_playlists and not self.playlists:
            return web.json_response({
                'loading': True,
            }, headers=self._cors_headers())

        if self._should_refresh() and not self._fetching_playlists:
            self._fetching_playlists = True
            log.info("Playlist view opened — refreshing in background")
            self._spawn(self._refresh_playlists(), name="refresh_playlists")

        return web.json_response(
            self.playlists,
            headers=self._cors_headers())

    async def _handle_developer_token(self, request):
        """Return the developer token for MusicKit JS."""
        if not self.auth.developer_token_valid:
            # First setup on a fresh device, or the startup fetch failed:
            # try again now rather than hand MusicKit nothing.
            await asyncio.get_running_loop().run_in_executor(
                None, self.auth.ensure_fresh_developer_token)
        if not self.auth.get_developer_token():
            return web.json_response(
                {'error': 'No Apple Music developer token — check the '
                          'device has internet access'},
                status=503, headers=self._cors_headers())
        return web.json_response(
            {'token': self.auth.get_developer_token()},
            headers=self._cors_headers())

    async def _handle_set_developer_token(self, request):
        """Save the owner's own developer token from the setup page; an
        empty one goes back to fetching from Music Assistant."""
        try:
            data = await request.json()
        except Exception:
            return web.Response(text='Bad request', status=400)
        reason = await asyncio.get_running_loop().run_in_executor(
            None, self.auth.set_own_developer_token, data.get('token', ''))
        if reason:
            return web.json_response({'error': reason}, status=400,
                                     headers=self._cors_headers())
        return web.json_response(
            {'status': 'ok', 'source': developer_token_source()},
            headers=self._cors_headers())

    async def _handle_setup(self, request):
        """Serve the Apple Music setup page (opened on phone via QR)."""
        is_reconnect = self.auth.revoked
        title = "RECONNECT APPLE MUSIC" if is_reconnect else "APPLE MUSIC SETUP"
        heading = "Reconnect your Apple Music account" if is_reconnect else "Connect your Apple Music account"
        desc = ("Your Apple Music session has expired. Tap below to reconnect."
                if is_reconnect else
                "Tap the button below to authorize BeoSound 5c to access your Apple Music library.")
        button_label = "Reconnect to Apple Music" if is_reconnect else "Connect to Apple Music"

        own_token_desc = {
            'env': "This device uses the developer token set in APPLE_MUSIC_DEV_TOKEN "
                   "(secrets.env), which takes precedence over anything saved here.",
            'user': "This device uses your own developer token.",
        }.get(developer_token_source(),
              "By default this device fetches a developer token from the "
              "Music Assistant project. If you have an Apple Developer account, "
              "you can paste a MusicKit developer token of your own instead.")

        # The developer token endpoint URL for MusicKit JS
        local_ip = _get_local_ip()
        if os.path.isfile(SSL_CERT) and os.path.isfile(SSL_KEY):
            base_url = f'https://{local_ip}:{SSL_PORT}'
        else:
            base_url = f'http://{local_ip}:{self.port}'

        html = f'''<!DOCTYPE html><html><head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>BeoSound 5c - Apple Music Setup</title>
<style>
*{{box-sizing:border-box;margin:0;padding:0}}
body{{font-family:'Helvetica Neue',-apple-system,sans-serif;background:#000;color:#fff;padding:20px;line-height:1.7}}
.container{{max-width:500px;margin:0 auto}}
.header{{text-align:center;margin-bottom:30px;padding-bottom:20px;border-bottom:1px solid #333}}
h1{{font-size:24px;font-weight:300;letter-spacing:2px;margin-bottom:8px}}
.subtitle{{color:#666;font-size:14px}}
.step{{background:#111;border-radius:8px;padding:20px;margin-bottom:16px;border:1px solid #222}}
.step-number{{display:inline-flex;align-items:center;justify-content:center;width:28px;height:28px;border:2px solid #FC3C44;color:#FC3C44;border-radius:50%;font-weight:600;font-size:14px;margin-right:12px}}
.step-title{{font-size:16px;font-weight:500;margin-bottom:12px;display:flex;align-items:center}}
.step-content{{color:#999;font-size:14px;margin-left:40px}}
.step-content p{{margin-bottom:8px}}
a{{color:#999;text-decoration:underline}}a:hover{{color:#fff}}
.submit-btn{{display:block;width:100%;padding:14px;margin-top:20px;background:#FC3C44;border:none;border-radius:4px;color:#fff;font-size:16px;font-weight:600;cursor:pointer;text-align:center;text-decoration:none}}
.submit-btn:hover{{background:#e0353c}}
.submit-btn:disabled{{background:#333;color:#666;cursor:not-allowed}}
.note{{background:#0a0a0a;border:1px solid #222;border-radius:4px;padding:12px;margin:12px 0;font-size:13px;color:#666}}
.status{{text-align:center;margin-top:20px;color:#666;font-size:14px;display:none}}
.status.show{{display:block}}
.ok-container{{display:none;text-align:center;margin-top:30px}}
.ok{{width:80px;height:80px;border:3px solid #FC3C44;border-radius:50%;display:flex;align-items:center;justify-content:center;margin:0 auto 20px;font-size:36px;color:#FC3C44}}
</style></head><body>
<div class="container">
<div class="header"><h1>{title}</h1><div class="subtitle">BeoSound 5c</div></div>
<div class="note">Uses Apple's MusicKit to securely connect. Your password is never shared.</div>
<div id="setup-form">
<div class="step">
    <div class="step-title"><span class="step-number">1</span>{heading}</div>
    <div class="step-content">
        <p>{desc}</p>
        <button id="auth-btn" class="submit-btn" disabled>{button_label}</button>
        <div id="status" class="status">Loading MusicKit...</div>
    </div>
</div>
<details class="step" id="own-token">
    <summary class="step-title" style="cursor:pointer">Advanced: your own developer token</summary>
    <div class="step-content" style="margin-left:0">
        <p>{own_token_desc}</p>
        <p>Leave it empty and save to go back to fetching one automatically.</p>
        <textarea id="own-token-input" rows="4" style="width:100%;background:#000;color:#fff;border:1px solid #333;border-radius:4px;padding:8px;font-family:monospace;font-size:12px" placeholder="eyJhbGciOiJFUzI1NiIs..."></textarea>
        <button id="own-token-btn" class="submit-btn">Save token</button>
        <div id="own-token-status" class="status"></div>
    </div>
</details>
</div>
<div id="ok-container" class="ok-container">
    <div class="ok">&#10003;</div>
    <h1 style="font-size:24px;font-weight:300;margin-bottom:20px;letter-spacing:1px">Connected to Apple Music</h1>
    <p style="color:#999">Playlists are loading now.<br>You can close this page.</p>
    <p class="note" style="margin-top:30px">The BeoSound 5c screen will update automatically.</p>
</div>
</div>

<script src="https://js-cdn.music.apple.com/musickit/v3/musickit.js" data-web-components
        crossorigin></script>
<script>
const BASE_URL = '{base_url}';
const statusEl = document.getElementById('status');
const authBtn = document.getElementById('auth-btn');

statusEl.classList.add('show');

document.addEventListener('musickitloaded', async () => {{
    try {{
        // Fetch developer token from our service
        const resp = await fetch(BASE_URL + '/developer-token');
        const {{ token, error }} = await resp.json();
        if (!token) throw new Error(error || 'no developer token');

        await MusicKit.configure({{
            developerToken: token,
            app: {{
                name: 'BeoSound 5c',
                build: '1.0',
            }},
        }});

        statusEl.textContent = 'Ready to connect';
        authBtn.disabled = false;
    }} catch (e) {{
        statusEl.textContent = 'Error: ' + e.message;
        console.error('MusicKit configure error:', e);
    }}
}});

document.getElementById('own-token-btn').addEventListener('click', async () => {{
    const btn = document.getElementById('own-token-btn');
    const st = document.getElementById('own-token-status');
    btn.disabled = true;
    st.textContent = 'Checking with Apple...';
    st.classList.add('show');
    try {{
        const resp = await fetch(BASE_URL + '/developer-token', {{
            method: 'POST',
            headers: {{ 'Content-Type': 'application/json' }},
            body: JSON.stringify({{ token: document.getElementById('own-token-input').value }}),
        }});
        const res = await resp.json();
        if (!resp.ok) throw new Error(res.error || resp.status);
        st.textContent = 'Saved. Reloading...';
        setTimeout(() => location.reload(), 800);
    }} catch (e) {{
        st.textContent = 'Not saved: ' + e.message;
        btn.disabled = false;
    }}
}});

authBtn.addEventListener('click', async () => {{
    authBtn.disabled = true;
    statusEl.textContent = 'Authorizing...';
    statusEl.classList.add('show');

    try {{
        const music = MusicKit.getInstance();
        const userToken = await music.authorize();

        statusEl.textContent = 'Saving credentials...';

        // Detect storefront
        let storefront = 'us';
        try {{
            const sfResp = await music.api.music('/v1/me/storefront');
            if (sfResp && sfResp.data && sfResp.data.data && sfResp.data.data[0]) {{
                storefront = sfResp.data.data[0].id;
            }}
        }} catch (e) {{
            console.warn('Could not detect storefront:', e);
        }}

        // Send to our service
        const resp = await fetch(BASE_URL + '/callback', {{
            method: 'POST',
            headers: {{ 'Content-Type': 'application/json' }},
            body: JSON.stringify({{ user_token: userToken, storefront: storefront }}),
        }});

        if (resp.ok) {{
            document.getElementById('setup-form').style.display = 'none';
            document.getElementById('ok-container').style.display = 'block';
        }} else {{
            const err = await resp.text();
            statusEl.textContent = 'Error: ' + err;
            authBtn.disabled = false;
        }}
    }} catch (e) {{
        statusEl.textContent = 'Authorization failed: ' + e.message;
        authBtn.disabled = false;
        console.error('Auth error:', e);
    }}
}});
</script>
</body></html>'''
        return web.Response(text=html, content_type='text/html')

    async def _handle_callback(self, request):
        """Handle callback from MusicKit JS — save user token."""
        try:
            data = await request.json()
            user_token = data.get('user_token', '').strip()
            storefront = data.get('storefront', 'us').strip()

            if not user_token:
                return web.Response(text='No user token received', status=400)

            try:
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, save_tokens, user_token, storefront)
                log.info("User token saved (storefront: %s)", storefront)
            except Exception as e:
                log.warning("Could not save tokens to disk (%s) — using in-memory", e)

            self.auth.set_credentials(user_token, storefront)
            self._detect_player()

            await self.register("available")

            # Kick off playlist refresh
            self._fetching_playlists = True
            if self._refresh_task:
                self._refresh_task.cancel()
            self._refresh_task = asyncio.create_task(
                self._delayed_refresh(delay=0))

            if not self._nightly_task or self._nightly_task.done():
                self._nightly_task = asyncio.create_task(
                    self._nightly_refresh_loop())

            return web.json_response(
                {'status': 'ok', 'message': 'Connected'},
                headers=self._cors_headers())

        except Exception as e:
            log.error("Callback failed: %s", e)
            return web.Response(text=f'Setup failed: {e}', status=500)

    async def _handle_logout(self, request):
        """HTTP endpoint for logout — called from system.html."""
        await self._logout()
        return web.json_response(
            {'status': 'ok', 'message': 'Logged out'},
            headers=self._cors_headers())


if __name__ == '__main__':
    service = AppleMusicService()
    asyncio.run(service.run())
