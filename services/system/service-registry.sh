#!/bin/bash
# Service registry — single source of truth for BeoSound 5c service names,
# descriptions, and optional-source metadata.
# Sourced by install-services.sh and status-services.sh.

# All service unit files (for install / copy / final status)
# shellcheck disable=SC2034  # every array here is consumed by sourcing scripts

ALL_SERVICES=(
    "beo-http.service"
    "beo-player-sonos.service"
    "beo-player-bluesound.service"
    "beo-player-heos.service"
    "beo-player-wiim.service"
    "beo-player-mozart.service"
    "beo-player-ase.service"
    "beo-player-local.service"
    "beo-librespot.service"
    "beo-shairport.service"
    "beo-input.service"
    "beo-router.service"
    "beo-masterlink.service"
    "beo-bluetooth.service"
    "beo-source-cd.service"
    "beo-source-spotify.service"
    "beo-source-apple-music.service"
    "beo-source-tidal.service"
    "beo-source-plex.service"
    "beo-source-jellyfin.service"
    "beo-source-usb.service"
    "beo-source-news.service"
    "beo-source-radio.service"
    "beo-source-airplay.service"
    "beo-airplay-out.service"
    "beo-cast.service"
    "beo-source-inputs.service"
    "beo-visualizer.service"
    "beo-ui.service"
    "beo-notify-failure@.service"
    "beo-health.service"
    "beo-health.timer"
)

# User-facing services (for status display — excludes infra-only units)
STATUS_SERVICES=(
    "beo-http.service"
    "beo-player-sonos.service"
    "beo-player-bluesound.service"
    "beo-player-heos.service"
    "beo-player-wiim.service"
    "beo-player-mozart.service"
    "beo-player-ase.service"
    "beo-player-local.service"
    "beo-librespot.service"
    "beo-shairport.service"
    "beo-input.service"
    "beo-router.service"
    "beo-masterlink.service"
    "beo-bluetooth.service"
    "beo-source-cd.service"
    "beo-source-spotify.service"
    "beo-source-apple-music.service"
    "beo-source-tidal.service"
    "beo-source-plex.service"
    "beo-source-jellyfin.service"
    "beo-source-usb.service"
    "beo-source-news.service"
    "beo-source-radio.service"
    "beo-source-airplay.service"
    "beo-airplay-out.service"
    "beo-cast.service"
    "beo-source-inputs.service"
    "beo-visualizer.service"
    "beo-ui.service"
)

# Service descriptions (for status display)
declare -A SERVICE_DESC
SERVICE_DESC["beo-http.service"]="HTTP Web Server (Port 8000)"
SERVICE_DESC["beo-player-sonos.service"]="Sonos Player (Port 8766)"
SERVICE_DESC["beo-player-bluesound.service"]="BlueSound Player (Port 8766)"
SERVICE_DESC["beo-player-heos.service"]="HEOS Player (Port 8766)"
SERVICE_DESC["beo-player-wiim.service"]="WiiM / LinkPlay Player (Port 8766)"
SERVICE_DESC["beo-player-mozart.service"]="B&O Mozart Player (Port 8766)"
SERVICE_DESC["beo-player-ase.service"]="B&O ASE Player (Port 8766)"
SERVICE_DESC["beo-player-local.service"]="Local Player (Port 8766)"
SERVICE_DESC["beo-librespot.service"]="go-librespot (Spotify Connect)"
SERVICE_DESC["beo-shairport.service"]="shairport-sync (AirPlay 2 receiver)"
SERVICE_DESC["beo-input.service"]="Hardware Input Server (Port 8765)"
SERVICE_DESC["beo-router.service"]="Event Router (Port 8770)"
SERVICE_DESC["beo-masterlink.service"]="MasterLink Sniffer"
SERVICE_DESC["beo-bluetooth.service"]="Bluetooth Remote Service"
SERVICE_DESC["beo-source-cd.service"]="CD Source (Port 8769)"
SERVICE_DESC["beo-source-usb.service"]="USB File Source (Port 8773)"
SERVICE_DESC["beo-source-spotify.service"]="Spotify Source (Port 8771)"
SERVICE_DESC["beo-source-apple-music.service"]="Apple Music Source (Port 8774)"
SERVICE_DESC["beo-source-tidal.service"]="TIDAL Source (Port 8777)"
SERVICE_DESC["beo-source-plex.service"]="Plex Source (Port 8778)"
SERVICE_DESC["beo-source-jellyfin.service"]="Jellyfin Source (Port 8781)"
SERVICE_DESC["beo-source-news.service"]="News Source (Port 8776)"
SERVICE_DESC["beo-source-radio.service"]="Radio Source (Port 8779)"
SERVICE_DESC["beo-source-airplay.service"]="AirPlay Source (Port 8782)"
# Exits cleanly at startup when no speakers are configured, so it is listed
# unconditionally rather than gated like the optional sources.
SERVICE_DESC["beo-airplay-out.service"]="AirPlay Output (Port 8780)"
SERVICE_DESC["beo-source-inputs.service"]="Audio Inputs (Port 8783)"
SERVICE_DESC["beo-cast.service"]="Screen Mirroring (Port 8784)"
SERVICE_DESC["beo-visualizer.service"]="Visualizer Feed (Port 8785)"
SERVICE_DESC["beo-ui.service"]="Chromium UI Kiosk"

# Optional sources: menu_key|service|emoji|label
# Used by install-services.sh to start/skip based on config.json menu
OPTIONAL_SOURCES=(
    "CD|beo-source-cd.service|💿|CD source"
    "SPOTIFY|beo-source-spotify.service|🎵|Spotify source"
    "APPLE MUSIC|beo-source-apple-music.service|🍎|Apple Music source"
    "TIDAL|beo-source-tidal.service|🎵|TIDAL source"
    "PLEX|beo-source-plex.service|🎵|Plex source"
    "JELLYFIN|beo-source-jellyfin.service|🎵|Jellyfin source"
    "USB|beo-source-usb.service|💾|USB source"
    "NEWS|beo-source-news.service|📰|News source"
    "RADIO|beo-source-radio.service|📻|Radio Browser source"
    "AIRPLAY|beo-source-airplay.service|📶|AirPlay source"
    # Not menu keys: config sections. The audio inputs' menu entries are
    # named freely, and the visualizer has no menu entry at all, it draws
    # behind PLAYING.
    "audio_inputs|beo-source-inputs.service|🎚️|Audio inputs"
    "visualizer|beo-visualizer.service|📊|Visualizer feed"
)
