# BeoSound 5c
# Copyright (C) 2024-2026 Markus Kirsten
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Attribution required — see LICENSE, Section 7(b).

"""
What the user chose on the device itself (SYSTEM > Display).

Kept apart from config.json: that is the installer's, is written as a whole by
the web config page, and needs a restart. The browser can't keep it either: on
a hardened SD card its profile is in memory.
"""

import json
import logging
import os

log = logging.getLogger("beo-router.display")

PATH = os.path.join(os.getenv("BS5C_CONFIG_DIR", "/etc/beosound5c"), "display.json")
VIEWS = ("classic", "orbit", "dock", "curve", "edge")

_VALID = {
    "playing_view": lambda v: v in VIEWS,
}


def _only_valid(data) -> dict:
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if k in _VALID and _VALID[k](v)}


class DisplaySettings:
    """Only what was chosen is in here; the UI has the defaults."""

    def __init__(self, path: str | None = None):
        self._path = path or PATH
        self.values: dict = {}
        try:
            with open(self._path) as f:
                self.values = _only_valid(json.load(f))
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            log.warning("Display settings not read: %s", e)

    def change(self, data) -> dict:
        """Take over what is valid, or raise ValueError if nothing is."""
        changes = _only_valid(data)
        if not changes:
            raise ValueError(f"expected one of {sorted(_VALID)}")
        self.values = {**self.values, **changes}
        return changes

    def save(self) -> bool:
        tmp = f"{self._path}.tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(self.values, f, indent=2)
            os.replace(tmp, self._path)
            return True
        except OSError as e:
            log.warning("Display settings not saved, kept until a restart: %s", e)
            return False
