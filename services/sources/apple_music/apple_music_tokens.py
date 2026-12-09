"""Token store wrapper for Apple Music user credentials."""

import os

from lib.token_store import TokenStore

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_store = TokenStore("apple_music_tokens.json", dev_dir=SCRIPT_DIR)
# Separate store for the auto-fetched developer token: save_tokens()
# rewrites the whole user-token dict on every login, which would wipe it.
_dev_store = TokenStore("apple_music_dev_token.json", dev_dir=SCRIPT_DIR)


def load_tokens():
    return _store.load()


def save_tokens(user_token, storefront):
    return _store.save({
        "user_token": user_token,
        "storefront": storefront,
    })


def delete_tokens():
    return _store.delete()


def load_dev_token():
    data = _dev_store.load()
    return (data or {}).get("developer_token")


def load_dev_token_source():
    """'user' for a token the owner entered, 'music_assistant' for a fetched
    one (files written before this field existed were all fetched)."""
    data = _dev_store.load()
    if not data or not data.get("developer_token"):
        return None
    return data.get("source", "music_assistant")


def save_dev_token(token, source="music_assistant"):
    return _dev_store.save({"developer_token": token, "source": source})


def delete_dev_token():
    return _dev_store.delete()
