"""
Pluggable volume adapters for BeoSound 5c audio outputs.

Each adapter handles volume control, power management, and debouncing for a
specific output type.  The factory function ``create_volume_adapter`` reads
config.json and returns the correct adapter.

Supported types:
  - ``beolab5``                 – BeoLab 5 via controller REST API (default)
  - ``sonos``                  – Sonos speaker via SoCo library
  - ``bluesound``              – BlueSound speaker via BluOS HTTP API
  - ``heos``                   – Denon HEOS device via HEOS CLI protocol
  - ``wiim``                   – WiiM / LinkPlay speaker via LinkPlay HTTP API
  - ``powerlink``              – B&O speakers via masterlink.py mixer HTTP API
  - ``c4amp``                  – Control4 amplifier via UDP
  - ``hdmi``                   – HDMI1 audio output (ALSA software volume)
  - ``spdif``                  – S/PDIF HAT output (ALSA software volume)
  - ``rca``                    – RCA analog output (no volume control)
"""

import logging

import aiohttp

from ..active_target import effective_player_ip
from ..config import cfg
from .base import VolumeAdapter
from .beolab5 import BeoLab5Volume
from .bluesound import BluesoundVolume
from .c4amp import C4AmpVolume
from .hdmi import HdmiVolume
from .heos import HeosVolume
from .local import LocalVolume
from .powerlink import PowerLinkVolume
from .ase import AseVolume
from .mozart import MozartVolume
from .rca import RcaVolume
from .sonos import SonosVolume
from .spdif import SpdifVolume
from .wiim import WiimVolume

logger = logging.getLogger("beo-router.volume")

__all__ = [
    "VolumeAdapter",
    "LocalVolume",
    "BeoLab5Volume",
    "BluesoundVolume",
    "C4AmpVolume",
    "HdmiVolume",
    "HeosVolume",
    "PowerLinkVolume",
    "RcaVolume",
    "SonosVolume",
    "SpdifVolume",
    "WiimVolume",
    "MozartVolume",
    "AseVolume",
    "infer_volume_type",
    "create_volume_adapter",
]


def infer_volume_type() -> str:
    """Infer the volume adapter type from config.json.

    Returns the explicit ``volume.type`` if set, otherwise derives it from
    ``player.type``: sonos/bluesound/heos map to themselves, local/powerlink
    map to "powerlink", everything else defaults to "beolab5".
    """
    vol_type = cfg("volume", "type")
    if vol_type is None:
        player_type = str(cfg("player", "type", default="")).lower()
        if player_type in ("sonos", "bluesound", "heos", "wiim", "mozart", "ase"):
            vol_type = player_type
        elif player_type in ("local", "powerlink"):
            vol_type = "powerlink"
        else:
            vol_type = "beolab5"
    return str(vol_type).lower()


def create_volume_adapter(session: aiohttp.ClientSession) -> VolumeAdapter:
    """Create the right volume adapter based on config.json.

    Reads from config.json "volume" section:
      type        – "beolab5", "sonos", "bluesound", "heos",
                    "powerlink", "c4amp", "hdmi", "spdif", or "rca".
                    If omitted, defaults to player.type for
                    sonos/bluesound/heos, "powerlink" for local/powerlink,
                    otherwise "beolab5".
      host        – target host/IP (not used by hdmi/spdif/rca/powerlink-localhost)
      max         – max volume percentage (default 70)
      zone        – C4 amp output zone, e.g. "01" (c4amp only, default "01")
      input       – C4 amp source input for power_on (c4amp only, default "01")
      mixer_port  – masterlink.py mixer HTTP port (default 8768, powerlink only)
    """
    vol_type = infer_volume_type()
    player_type = str(cfg("player", "type", default="")).lower()
    # Default host: when volume goes to the player itself, use the active
    # target IP so volume follows a SPEAKERS "Play here" retarget. A
    # different device (e.g. a Sonos Connect feeding a BeoConnect Core's
    # line in, volume on the Core) needs volume.host set.
    vol_host_default = "beolab5-controller.local"
    if (vol_type in ("sonos", "bluesound", "heos", "wiim", "mozart", "ase")
            and vol_type == player_type and not cfg("volume", "host")):
        vol_host_default = effective_player_ip()
    elif vol_type == "powerlink" and not cfg("volume", "host"):
        vol_host_default = "localhost"
    vol_host = cfg("volume", "host", default=vol_host_default)
    vol_max = int(cfg("volume", "max", default=70))

    if vol_type == "powerlink":
        host = cfg("volume", "host", default="localhost")
        port = int(cfg("volume", "mixer_port", default=8768))
        vol_default = int(cfg("volume", "default", default=30))
        logger.info("Volume adapter: PowerLink via masterlink.py @ %s:%d (max %d, default %d)",
                     host, port, vol_max, vol_default)
        return PowerLinkVolume(host, vol_max, vol_default, session, port)
    elif vol_type == "c4amp":
        zone = str(cfg("volume", "zone", default="01"))
        input_id = str(cfg("volume", "input", default="01"))
        logger.info("Volume adapter: C4 amp @ %s zone %s (max %d%%)",
                     vol_host, zone, vol_max)
        return C4AmpVolume(vol_host, vol_max, zone, input_id)
    elif vol_type == "bluesound":
        logger.info("Volume adapter: BlueSound @ %s (max %d%%)", vol_host, vol_max)
        return BluesoundVolume(vol_host, vol_max, session)
    elif vol_type == "heos":
        logger.info("Volume adapter: HEOS @ %s (max %d%%)", vol_host, vol_max)
        return HeosVolume(vol_host, vol_max)
    elif vol_type == "sonos":
        logger.info("Volume adapter: Sonos @ %s (max %d%%)", vol_host, vol_max)
        return SonosVolume(vol_host, vol_max)
    elif vol_type == "wiim":
        logger.info("Volume adapter: WiiM / LinkPlay @ %s (max %d%%)", vol_host, vol_max)
        return WiimVolume(vol_host, vol_max, session)
    elif vol_type == "mozart":
        logger.info("Volume adapter: B&O Mozart @ %s (max %d%%)", vol_host, vol_max)
        return MozartVolume(vol_host, vol_max, session)
    elif vol_type == "ase":
        logger.info("Volume adapter: B&O ASE @ %s (max %d%%)", vol_host, vol_max)
        return AseVolume(vol_host, vol_max, session)
    elif vol_type == "hdmi":
        logger.info("Volume adapter: HDMI1 ALSA software volume (max %d%%)", vol_max)
        return HdmiVolume(vol_max)
    elif vol_type == "spdif":
        logger.info("Volume adapter: S/PDIF ALSA software volume (max %d%%)", vol_max)
        return SpdifVolume(vol_max)
    elif vol_type == "rca":
        logger.info("Volume adapter: RCA analog output (no volume control, max %d%%)", vol_max)
        return RcaVolume(vol_max)
    else:
        logger.info("Volume adapter: BeoLab 5 @ %s (max %d%%)", vol_host, vol_max)
        return BeoLab5Volume(vol_host, vol_max, session)
