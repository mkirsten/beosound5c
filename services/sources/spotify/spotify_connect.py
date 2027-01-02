"""
Spotify Connect control via the Web API.

For network players that can't consume Spotify ShareLinks (BlueSound, HEOS,
WiiM), the BS5c drives the speaker's *built-in* Spotify Connect receiver
through the Spotify Web API instead of handing a share URI to the player:
enumerate Connect devices, pick the target, and start/transfer playback there.

Requires Spotify Premium (Connect control is Premium-only) and the target
speaker logged into the same Spotify account. Reuses the source's existing
PKCE OAuth token (scopes user-read/modify-playback-state are already granted).

EXPERIMENTAL — not yet validated against real hardware / a Premium account.
"""

import json
import logging
import time

import aiohttp

log = logging.getLogger('beo-source-spotify')

API = "https://api.spotify.com/v1"


DEFAULT_BLOCK = 60   # seconds to leave Spotify alone after a 429 without Retry-After
TOKEN_RETRY_INTERVAL = 30   # seconds between new tokens fetched because of a 401


class SpotifyUnavailable(Exception):
    """Spotify didn't answer, which says nothing about what is playing."""


class SpotifyConnect:
    _blocked_until = 0.0
    _next_token_retry = 0.0

    @property
    def blocked(self) -> bool:
        """True while Spotify has told us to stop asking (429)."""
        return time.monotonic() < self._blocked_until

    def _block(self, retry_after):
        try:
            seconds = max(1, int(retry_after))
        except (TypeError, ValueError):
            seconds = DEFAULT_BLOCK
        self._blocked_until = time.monotonic() + seconds
        log.warning("Spotify Web API: too many requests; not asking again for %d s "
                    "(until %s)", seconds,
                    time.strftime("%H:%M:%S", time.localtime(time.time() + seconds)))

    def __init__(self, auth, preferred_name: str = ""):
        self._auth = auth
        self._preferred = (preferred_name or "").strip().lower()
        self._device_id = None
        self._session = None

    def _get_session(self):
        # Reuse one session for the service lifetime instead of opening a fresh
        # one per request (correct but wasteful — one TCP handshake each call).
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def close(self):
        if self._session is not None and not self._session.closed:
            await self._session.close()

    async def _req(self, method: str, path: str, *, params=None, body=None):
        """Return (status, parsed_json_or_None). Never raises. While blocked,
        answers 429 without asking Spotify. If Spotify refuses the access
        token (401), asks once more with a new one."""
        status, data, token = await self._send(method, path, params, body)
        if status == 401 and time.monotonic() >= self._next_token_retry:
            # Not for every request: a new token may be refused as well.
            self._next_token_retry = time.monotonic() + TOKEN_RETRY_INTERVAL
            log.warning("Spotify refused the access token; getting a new one")
            self._auth.reject_token(token)
            status, data, _ = await self._send(method, path, params, body)
        return status, data

    async def _send(self, method, path, params, body):
        """One request: (status, parsed_json_or_None, token used)."""
        if self.blocked:
            return 429, None, None
        try:
            token = await self._auth.get_token()
        except Exception as e:
            log.warning("Spotify Connect: no token: %s", e)
            return 0, None, None
        try:
            async with self._get_session().request(
                method, f"{API}{path}", params=params, json=body,
                headers={"Authorization": f"Bearer {token}"},
                timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status == 429:
                    self._block(resp.headers.get("Retry-After"))
                text = await resp.text()
                data = None
                if text:
                    try:
                        data = json.loads(text)
                    except ValueError:
                        data = None
                return resp.status, data, token
        except Exception as e:
            log.warning("Spotify Connect %s %s failed: %s", method, path, e)
            return 0, None, token

    async def list_devices(self) -> list:
        status, data = await self._req("GET", "/me/player/devices")
        if status != 200 or not data:
            log.warning("Spotify Connect: couldn't list devices (HTTP %s)", status)
            return []
        return data.get("devices", [])

    async def resolve_device_id(self, refresh: bool = False):
        """Pick the target Connect device: preferred name > active > first.

        A device only appears here when it's awake and Connect-visible, so an
        offline speaker resolves to None (caller surfaces 'no active device')."""
        if self._device_id and not refresh:
            return self._device_id
        devices = await self.list_devices()
        chosen = None
        if self._preferred:
            chosen = next((d for d in devices
                           if self._preferred in (d.get("name") or "").lower()), None)
        if not chosen:
            chosen = next((d for d in devices if d.get("is_active")), None)
        if not chosen and devices:
            chosen = devices[0]
        self._device_id = chosen.get("id") if chosen else None
        if self._device_id:
            log.info("Spotify Connect target: %s", chosen.get("name"))
        else:
            log.warning("Spotify Connect: no available device "
                        "(is the speaker on and logged into Spotify?)")
        return self._device_id

    async def play(self, context_uri=None, uris=None, offset=None) -> bool:
        """Start playback of a context (playlist) or explicit track URIs on the
        target device. offset is a 0-based track index within the context."""
        device_id = await self.resolve_device_id(refresh=True)
        if not device_id:
            return False
        body = {}
        if context_uri:
            body["context_uri"] = context_uri
        if uris:
            body["uris"] = uris
        if offset is not None:
            body["offset"] = {"position": int(offset)}
        status, _ = await self._req(
            "PUT", "/me/player/play", params={"device_id": device_id}, body=body)
        return status in (200, 202, 204)

    async def _transport(self, method: str, path: str) -> bool:
        device_id = await self.resolve_device_id()
        params = {"device_id": device_id} if device_id else None
        status, _ = await self._req(method, path, params=params)
        return status in (200, 202, 204)

    async def next(self) -> bool:
        return await self._transport("POST", "/me/player/next")

    async def previous(self) -> bool:
        return await self._transport("POST", "/me/player/previous")

    async def pause(self) -> bool:
        return await self._transport("PUT", "/me/player/pause")

    async def resume(self) -> bool:
        return await self._transport("PUT", "/me/player/play")

    @staticmethod
    def _track(item: dict) -> dict:
        album = item.get("album") or {}
        images = album.get("images") or []
        return {
            "title": item.get("name", ""),
            "artist": ", ".join(a.get("name", "") for a in item.get("artists", [])),
            "album": album.get("name", ""),
            "artwork": images[0]["url"] if images else "",
            "uri": item.get("uri", ""),
            "duration_ms": item.get("duration_ms"),
        }

    async def queue(self):
        """Return ``(current_uri, [upcoming tracks])``, or None."""
        status, data = await self._req("GET", "/me/player/queue")
        if status != 200 or not data:
            return None
        current = data.get("currently_playing") or {}
        return current.get("uri", ""), [self._track(t) for t in data.get("queue") or [] if t]

    async def currently_playing(self):
        """Return the current track dict from the Web API, or None if nothing
        is playing. Raises SpotifyUnavailable if Spotify didn't say."""
        asked_at = time.monotonic()
        status, data = await self._req("GET", "/me/player")
        answered_at = time.monotonic()
        if status not in (200, 204):
            raise SpotifyUnavailable(f"HTTP {status}")
        if not data:
            return None
        return {
            **self._track(data.get("item") or {}),
            "is_playing": bool(data.get("is_playing")),
            "position_ms": data.get("progress_ms"),
            # When position_ms was true: about halfway through the round trip.
            "read_at": (asked_at + answered_at) / 2,
        }
