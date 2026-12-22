"""Apple Music developer token: decoding Music Assistant's credential files.

The bundled token lapses every ~7 months; the service then pulls a fresh
one from the latest Music Assistant release. MA 2.10 moved its credentials
from obfuscated app_vars.py into an encrypted app_secrets.json, and the old
scraper silently found nothing, leaving every BS5c with an expired key
(issue #28). These tests build both formats the way MA does and check the
decoder reads them.
"""

import base64
import hashlib
import hmac
import json
import time

from sources.apple_music import apple_music_auth as auth


def _jwt(exp):
    def b64(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    return f"{b64({'alg': 'ES256', 'typ': 'JWT'})}.{b64({'exp': exp})}.sig"


def _ma_app_secrets(token, salt=b"0123456789abcdef"):
    """Encrypt *token* the way MA's build does (inverse of app_vars._codec)."""
    seed = b"\x00".join((salt, b"apple_music_token", b"music-assistant/app-vars/v1"))
    data = token.encode()
    stream = b"".join(hmac.new(seed, i.to_bytes(4, "big"), hashlib.sha256).digest()
                      for i in range(len(data) // 32 + 1))
    blob = bytes(a ^ b for a, b in zip(data, stream))
    return json.dumps({
        "salt": base64.b64encode(salt).decode(),
        "secrets": {
            "spotify_client_id": base64.b64encode(b"x" * 32).decode(),
            "apple_music_token": base64.b64encode(blob).decode(),
        },
    })


def test_app_secrets_json_yields_valid_token():
    tok = _jwt(int(time.time()) + 180 * 86400)
    assert auth._decode_ma_app_secrets(_ma_app_secrets(tok)) == tok


def test_app_secrets_json_rejects_expired_token():
    tok = _jwt(int(time.time()) - 86400)
    assert auth._decode_ma_app_secrets(_ma_app_secrets(tok)) is None


def test_app_secrets_json_without_apple_key():
    assert auth._decode_ma_app_secrets(json.dumps({"salt": "", "secrets": {}})) is None
    assert auth._decode_ma_app_secrets("not json") is None


def test_legacy_app_vars_py_still_decodes():
    tok = _jwt(int(time.time()) + 180 * 86400)
    parts = [base64.b64encode(s.encode()).decode()[::-1]
             for s in ("some-other-id", tok, "x" * 300)]
    src = f"_APP_VARS = _decode('{'acb2'.join(parts)}')\n"
    assert auth._decode_ma_app_vars(src) == tok



# ── Which token wins ─────────────────────────────────────────────────────────

import sys  # noqa: E402

import pytest  # noqa: E402

from lib.token_store import TokenStore  # noqa: E402


@pytest.fixture
def store(tmp_path, monkeypatch):
    """Point the developer-token store at a temp dir; no env override."""
    tokens = sys.modules["apple_music_tokens"]
    monkeypatch.setattr(tokens, "_dev_store", TokenStore(
        "apple_music_dev_token.json", dev_dir=str(tmp_path), prod_dir=str(tmp_path)))
    monkeypatch.delenv("APPLE_MUSIC_DEV_TOKEN", raising=False)
    return tokens


def _no_fetch(monkeypatch, result=None):
    calls = []
    monkeypatch.setattr(auth, "fetch_ma_developer_token",
                        lambda: calls.append(1) or result)
    return calls


def test_no_token_until_fetched(store, monkeypatch):
    fresh = _jwt(int(time.time()) + 180 * 86400)
    calls = _no_fetch(monkeypatch, fresh)
    a = auth.AppleMusicAuth()
    assert a.get_developer_token() is None
    assert a.ensure_fresh_developer_token() is True
    assert calls == [1]
    assert a.get_developer_token() == fresh
    assert auth.developer_token_source() == "music_assistant"


def test_own_token_is_never_replaced(store, monkeypatch):
    own = _jwt(int(time.time()) + 5 * 86400)   # inside the 30-day refresh window
    store.save_dev_token(own, source="user")
    calls = _no_fetch(monkeypatch, _jwt(int(time.time()) + 180 * 86400))
    a = auth.AppleMusicAuth()
    assert a.ensure_fresh_developer_token() is True
    assert calls == []
    assert a.get_developer_token() == own


def test_env_token_wins(store, monkeypatch):
    store.save_dev_token(_jwt(int(time.time()) + 180 * 86400))
    env = _jwt(int(time.time()) + 90 * 86400)
    monkeypatch.setenv("APPLE_MUSIC_DEV_TOKEN", env)
    calls = _no_fetch(monkeypatch)
    a = auth.AppleMusicAuth()
    assert a.get_developer_token() == env
    assert auth.developer_token_source() == "env"
    assert a.ensure_fresh_developer_token() is True
    assert calls == []


def test_set_own_token_then_clear_goes_back_to_fetching(store, monkeypatch):
    own = _jwt(int(time.time()) + 180 * 86400)
    monkeypatch.setattr(auth, "check_developer_token", lambda t: None)
    fetched = _jwt(int(time.time()) + 100 * 86400)
    _no_fetch(monkeypatch, fetched)
    a = auth.AppleMusicAuth()
    assert a.set_own_developer_token(own) is None
    assert auth.developer_token_source() == "user"
    assert a.get_developer_token() == own
    assert a.set_own_developer_token("") is None
    assert auth.developer_token_source() == "music_assistant"
    assert a.get_developer_token() == fetched


def test_rejected_own_token_is_not_saved(store, monkeypatch):
    monkeypatch.setattr(auth, "check_developer_token", lambda t: "Apple rejected it (HTTP 401)")
    a = auth.AppleMusicAuth()
    assert a.set_own_developer_token(_jwt(int(time.time()) + 86400)) == "Apple rejected it (HTTP 401)"
    assert a.get_developer_token() is None


def test_old_cache_file_without_source_counts_as_fetched(store):
    store._dev_store.save({"developer_token": _jwt(int(time.time()) + 86400)})
    assert auth.developer_token_source() == "music_assistant"
