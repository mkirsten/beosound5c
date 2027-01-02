#!/bin/bash
# =============================================================================
# BeoSound 5c Installer — Apple Music on the local player
# =============================================================================
#
# Apple Music is DRM-protected, so mpv and go-librespot cannot play it. The
# local player plays it in a headless Chromium of its own, through Apple's
# web player (services/lib/musickit.py). Chromium is already installed for
# the UI. The one thing that browser needs and the UI's does not is the
# Widevine CDM: Raspberry Pi OS packages it for Chromium as libwidevinecdm0,
# plain Debian does not have it.
#
# Not gated on the menu, unlike AirPlay: this is one small package rather
# than a compile, and gating on config.json would skip it on every fresh
# install, where the config does not exist yet when system setup runs.
# Without it nothing breaks: the player says why in its log and Apple Music
# stays browse-only on a local player, as it was before.

install_apple_music_local() {
    log_section "Installing Apple Music playback support (local player)"

    if [ -f /opt/WidevineCdm/manifest.json ]; then
        log_info "Widevine CDM already installed"
    elif apt-get install -y libwidevinecdm0; then
        log_success "Widevine CDM installed"
    else
        log_warn "libwidevinecdm0 is not available from this system's package sources."
        log_warn "Apple Music will play on Sonos only. Everything else is unaffected."
        return 0
    fi

    log_success "Apple Music can play on the local player"
}
