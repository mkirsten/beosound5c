#!/usr/bin/env python3
"""Set or fetch the Apple Music developer token for the Apple Music source.

BeoSound 5c doesn't ship a developer token. Either use your own (from an
Apple Developer account), or let the device fetch one from the latest Music
Assistant release. The Apple Music service fetches by itself at startup and
before the token expires, but never replaces a token of your own.

Run on the device as your normal user (not sudo), the same user the service
runs as, so it can read and replace the file:

    python3 ~/beosound5c/tools/apple-music-token.py              # fetch from Music Assistant
    python3 ~/beosound5c/tools/apple-music-token.py --set TOKEN  # use your own
    python3 ~/beosound5c/tools/apple-music-token.py --print      # just print a fetched one
    sudo systemctl restart beo-source-apple-music

Fetching leaves a token of your own alone unless you add --force. You can
also set your own in APPLE_MUSIC_DEV_TOKEN in /etc/beosound5c/secrets.env
(that wins over everything), or on the Apple Music setup page.
"""

import argparse
import logging
import os
import sys
import time

SERVICES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "services")
sys.path.insert(0, SERVICES)
sys.path.insert(0, os.path.join(SERVICES, "sources", "apple_music"))

from apple_music_auth import (  # noqa: E402
    check_developer_token, developer_token_expiry, fetch_ma_developer_token)
from apple_music_tokens import load_dev_token_source, save_dev_token  # noqa: E402

SECRETS_ENV = "/etc/beosound5c/secrets.env"


def _env_token():
    """APPLE_MUSIC_DEV_TOKEN from the environment or secrets.env."""
    tok = os.environ.get("APPLE_MUSIC_DEV_TOKEN", "").strip()
    if tok:
        return tok
    try:
        with open(SECRETS_ENV) as f:
            for line in f:
                if line.startswith("APPLE_MUSIC_DEV_TOKEN="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def _expiry(token):
    return time.strftime("%Y-%m-%d", time.localtime(developer_token_expiry(token)))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--set", metavar="TOKEN", help="use your own developer token")
    ap.add_argument("--print", action="store_true",
                    help="print a token fetched from Music Assistant; save nothing")
    ap.add_argument("--force", action="store_true",
                    help="fetch even if you have set a token of your own")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    if args.print:
        token = fetch_ma_developer_token()
        if not token:
            sys.exit("No valid token found — check internet access and try again.")
        print(token)
        return

    if os.geteuid() == 0:
        sys.exit("Run this without sudo: the Apple Music service runs as your "
                 "user and must be able to read and replace the file.")

    if _env_token():
        print(f"Note: APPLE_MUSIC_DEV_TOKEN is set in {SECRETS_ENV}; it takes "
              "precedence over the token saved here.")

    if args.set:
        token = args.set.strip()
        reason = check_developer_token(token)
        if reason:
            sys.exit(f"Not saved: {reason}.")
        source = "user"
    else:
        if load_dev_token_source() == "user" and not args.force:
            sys.exit("You have set a token of your own; not replacing it. "
                     "Use --force to fetch one from Music Assistant instead.")
        token = fetch_ma_developer_token()
        if not token:
            sys.exit("No valid token found — check internet access and try again.")
        source = "music_assistant"

    path = save_dev_token(token, source=source)
    print(f"Saved to {path}, valid until {_expiry(token)}. "
          "Restart beo-source-apple-music to use it.")


if __name__ == "__main__":
    main()
