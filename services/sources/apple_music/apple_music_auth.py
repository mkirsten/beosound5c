"""
Apple Music authentication — developer token + user token management.

Developer token: not shipped in this repo. In order of preference:
  1. APPLE_MUSIC_DEV_TOKEN in /etc/beosound5c/secrets.env (your own).
  2. One entered on the Apple Music setup page, or saved with
     tools/apple-music-token.py --set (your own; source "user").
  3. Otherwise fetched at runtime from the latest Music Assistant release
     (Apache 2.0) and cached in apple_music_dev_token.json;
     ensure_fresh_developer_token() replaces it a month before it lapses.
     tools/apple-music-token.py does the same by hand.
Your own token (1 or 2) is never replaced by a fetched one.

User token: obtained via MusicKit JS authorization in the browser.
  - Stored in tokens.json, loaded at startup.
  - Expires after ~180 days; service detects 401 and sets revoked=True.
"""

import base64
import json
import logging
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from apple_music_tokens import (delete_dev_token, load_dev_token,
                                load_dev_token_source, load_tokens,
                                save_dev_token)

log = logging.getLogger('beo-source-apple-music')

# ── Developer Token ──

def developer_token_source():
    """Where the developer token comes from: 'env', 'user',
    'music_assistant', or None when there is none yet."""
    if os.environ.get('APPLE_MUSIC_DEV_TOKEN', '').strip():
        return 'env'
    return load_dev_token_source()


def _resolve_developer_token():
    """Return the developer token (see the module docstring for the order),
    even if expired (callers check validity), or None when there is none."""
    override = os.environ.get('APPLE_MUSIC_DEV_TOKEN', '').strip()
    if override:
        return override
    return load_dev_token() or None


def check_developer_token(token, timeout=10):
    """Ask Apple whether *token* works: a catalogue lookup needs only the
    developer token. Blocking — call in an executor. Returns None if it
    works, else a short reason."""
    import urllib.error
    import urllib.request
    if not _token_valid(token):
        return 'not a valid developer token, or it has expired'
    req = urllib.request.Request(
        'https://api.music.apple.com/v1/catalog/us/songs/203709340',
        headers={'Authorization': f'Bearer {token}',
                 'Origin': 'https://music.apple.com',
                 'User-Agent': 'Mozilla/5.0'})
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            return None
    except urllib.error.HTTPError as e:
        return f'Apple rejected it (HTTP {e.code})'
    except Exception as e:
        return f'could not reach Apple Music to check it ({e})'


def _token_valid(token, margin=0):
    """True if the JWT decodes and its exp is at least *margin*s away."""
    exp = developer_token_expiry(token)
    return bool(exp and exp > time.time() + margin)


MA_RELEASE_API = 'https://api.github.com/repos/music-assistant/server/releases/latest'


class _HttpRangeFile:
    """Minimal seekable file-like backed by HTTP range requests.

    Lets zipfile read a remote wheel's central directory + one member
    without downloading the whole 50+ MB archive — a Pi pulls only a few
    KB to extract its credentials file.
    """

    def __init__(self, url, timeout=20):
        import urllib.request
        self._url = url
        self._timeout = timeout
        self._pos = 0
        data, hdrs = self._fetch(0, 0)
        cr = hdrs.get('Content-Range', '')
        self.size = (int(cr.split('/')[-1]) if '/' in cr
                     else int(hdrs.get('Content-Length', 0)))

    def _fetch(self, start, end):
        import urllib.request
        req = urllib.request.Request(
            self._url,
            headers={'User-Agent': 'Mozilla/5.0',
                     'Range': f'bytes={start}-{end}'})
        with urllib.request.urlopen(req, timeout=self._timeout) as r:
            return r.read(), r.headers

    def seek(self, off, whence=0):
        self._pos = (off if whence == 0
                     else self._pos + off if whence == 1
                     else self.size + off)
        return self._pos

    def tell(self):
        return self._pos

    def seekable(self):
        return True

    def read(self, n=-1):
        if n is None or n < 0:
            n = self.size - self._pos
        if n == 0 or self._pos >= self.size:
            return b''
        data, _ = self._fetch(self._pos, min(self._pos + n, self.size) - 1)
        self._pos += len(data)
        return data


def _first_valid_jwt(candidates):
    """Return the first candidate that is a non-expired Apple developer token."""
    for cand in candidates:
        if cand and cand.startswith('eyJh') and _token_valid(cand, margin=86400):
            return cand
    return None


def _decode_ma_app_secrets(raw):
    """Pull the Apple Music JWT out of Music Assistant's app_secrets.json.

    MA 2.10+ ships its credentials as a JSON file of per-key XOR-encrypted
    values: the keystream is HMAC-SHA256 in counter mode, seeded with
    salt + NUL + key name + NUL + a fixed tag
    (music_assistant/helpers/app_vars.py, _keystream).
    """
    import hashlib
    import hmac
    try:
        data = json.loads(raw)
        salt = base64.b64decode(data['salt'])
        blob = base64.b64decode(data['secrets']['apple_music_token'])
    except (ValueError, KeyError, TypeError):
        return None
    seed = b'\x00'.join((salt, b'apple_music_token',
                         b'music-assistant/app-vars/v1'))
    stream = b''.join(
        hmac.new(seed, i.to_bytes(4, 'big'), hashlib.sha256).digest()
        for i in range(len(blob) // 32 + 1))
    try:
        token = bytes(a ^ b for a, b in zip(blob, stream)).decode()
    except UnicodeDecodeError:
        return None
    return _first_valid_jwt([token])


def _decode_ma_app_vars(src):
    """Pull a valid Apple Music JWT out of Music Assistant's app_vars.py.

    Releases before 2.10 obfuscate their credentials inline as
    base64(reversed(text)) joined on the 'acb2' separator. Rather than
    hardcode the index (it drifts between releases), decode every part and
    return the first that looks like a non-expired Apple developer token.
    """
    import re
    m = re.search(r"\('([^']{400,})'\)", src)
    if not m:
        return None
    cands = []
    for part in m.group(1).split('acb2'):
        try:
            cands.append(base64.b64decode(part[::-1]).decode())
        except Exception:
            continue
    return _first_valid_jwt(cands)


def fetch_ma_developer_token(timeout=20):
    """Fetch a fresh Apple Music developer token from the latest Music
    Assistant release wheel.

    Uses HTTP range requests so only a few KB are transferred. Blocking
    network I/O — call in an executor. Returns a validated token, or None.
    """
    import json
    import urllib.request
    import zipfile

    try:
        req = urllib.request.Request(
            MA_RELEASE_API, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            rel = json.loads(r.read())
        wheel_url = next(
            (a['browser_download_url'] for a in rel.get('assets', [])
             if a['name'].endswith('-py3-none-any.whl')), None)
        if not wheel_url:
            log.warning("No wheel asset in the latest Music Assistant release")
            return None

        rf = _HttpRangeFile(wheel_url, timeout=timeout)
        with zipfile.ZipFile(rf) as z:
            names = set(z.namelist())
            token = None
            if 'music_assistant/helpers/app_secrets.json' in names:
                token = _decode_ma_app_secrets(
                    z.read('music_assistant/helpers/app_secrets.json').decode())
            if not token and 'music_assistant/helpers/app_vars.py' in names:
                token = _decode_ma_app_vars(
                    z.read('music_assistant/helpers/app_vars.py').decode())
        if token:
            exp = developer_token_expiry(token)
            log.info("Fetched Apple Music developer token from %s (expires %s)",
                     rel.get('tag_name', '?'),
                     time.strftime('%Y-%m-%d', time.localtime(exp)))
            return token
        log.warning("No usable developer token in the Music Assistant release")
    except Exception as e:
        log.warning("Could not fetch developer token from Music Assistant: %s", e)
    return None


def developer_token_expiry(token=None):
    """Return the JWT ``exp`` epoch of the developer token, or None if
    it can't be decoded."""
    token = token or _resolve_developer_token()
    if not token:
        return None
    try:
        seg = token.split('.')[1]
        seg += '=' * (-len(seg) % 4)
        return json.loads(base64.urlsafe_b64decode(seg)).get('exp')
    except Exception:
        return None


class AppleMusicAuth:
    """Manages Apple Music tokens for the long-running service."""

    def __init__(self):
        self._user_token = None
        self._storefront = None
        self.revoked = False
        # Check the cached/override developer token's exp up front — an
        # expired developer token 401s every request, which looks exactly
        # like user-token revocation but is NOT fixable by re-auth.
        exp = developer_token_expiry()
        self.developer_token_valid = bool(exp and exp > time.time())
        if not exp:
            log.info("No Apple Music developer token yet — fetching one "
                     "from Music Assistant.")
        elif not self.developer_token_valid:
            log.warning("Apple Music developer token expired (exp=%s) — "
                        "fetching a new one from Music Assistant.", exp)

    def load(self):
        """Load user token from token store. Returns True if valid credentials found."""
        tokens = load_tokens()
        if tokens and tokens.get('user_token'):
            self._user_token = tokens['user_token']
            self._storefront = tokens.get('storefront', 'us')
            log.info("Apple Music user token loaded (storefront: %s)", self._storefront)
            return True
        if tokens is not None:
            log.info("Token file exists but incomplete — waiting for setup")
        else:
            log.info("No Apple Music tokens found — use the /setup page to connect")
        return False

    def set_credentials(self, user_token, storefront='us'):
        """Set credentials directly (used after MusicKit JS callback)."""
        self._user_token = user_token
        self._storefront = storefront
        self.revoked = False

    def clear(self):
        """Clear all user credentials."""
        self._user_token = None
        self._storefront = None

    def get_developer_token(self):
        """Return the developer token string (override-aware), or None."""
        return _resolve_developer_token()

    def ensure_fresh_developer_token(self):
        """Fetch a replacement developer token when the resolved one is
        expired or within 30 days of expiry. Blocking network I/O — call
        in an executor. Returns True if a valid token is available.

        No-op when the owner supplied their own token (APPLE_MUSIC_DEV_TOKEN
        or the setup page): they chose it on purpose, so we don't replace it.
        """
        if developer_token_source() in ('env', 'user'):
            # The owner's own token: never replace it with a fetched one.
            self.developer_token_valid = _token_valid(_resolve_developer_token())
            if not self.developer_token_valid:
                log.error("Your own Apple Music developer token has expired — "
                          "enter a new one on the setup page, or clear it to "
                          "fetch one from Music Assistant.")
            return self.developer_token_valid
        if _token_valid(_resolve_developer_token(), margin=30 * 86400):
            self.developer_token_valid = True
            return True
        token = fetch_ma_developer_token()
        if token:
            try:
                save_dev_token(token)
            except Exception as e:
                log.warning("Could not persist fetched developer token: %s", e)
            self.developer_token_valid = True
            return True
        self.developer_token_valid = _token_valid(_resolve_developer_token())
        if not self.developer_token_valid:
            log.error("No valid Apple Music developer token: fetching from "
                      "Music Assistant failed. Retry with "
                      "tools/apple-music-token.py, or set APPLE_MUSIC_DEV_TOKEN "
                      "in /etc/beosound5c/secrets.env.")
        return self.developer_token_valid

    def set_own_developer_token(self, token):
        """Save the owner's own developer token, or with an empty *token*
        go back to fetching one from Music Assistant. Blocking — call in an
        executor. Returns None on success, else a reason."""
        token = (token or '').strip()
        if not token:
            if load_dev_token_source() == 'user':
                delete_dev_token()
            return None if self.ensure_fresh_developer_token() else \
                'no token could be fetched from Music Assistant'
        reason = check_developer_token(token)
        if reason:
            return reason
        save_dev_token(token, source='user')
        self.developer_token_valid = _token_valid(_resolve_developer_token())
        log.info("Using your own Apple Music developer token%s",
                 " (APPLE_MUSIC_DEV_TOKEN still takes precedence)"
                 if developer_token_source() == 'env' else "")
        return None

    def get_user_token(self):
        """Return the stored user token."""
        return self._user_token

    @property
    def storefront(self):
        return self._storefront or 'us'

    @property
    def is_configured(self):
        return bool(self._user_token and self.developer_token_valid)
