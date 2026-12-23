#!/bin/bash
# Post-update migration — run as root after each OTA update.
# Handles system-level changes that the service user can't do:
#   - service files: refreshes /etc/systemd/system/beo-*.service from repo templates
#   - sudoers: writes the current NOPASSWD entries
#   - tone filter-chain: syncs install/configs/53-beosound5c-tone.conf into
#     /etc/pipewire/filter-chain.conf.d/ and bounces the user's filter-chain
#     service if the conf changed
#   - daemon-reload: picks up any changed service definitions
#   - pip packages: installs any new Python dependencies
#   - service restart: schedules services/system/restart-services.sh in a
#     transient systemd unit (see the last step for why not inline)
#
# Idempotent — safe to run multiple times.
#
# Called automatically by the OTA updater (input.py) via:
#   sudo <base>/install/post-update.sh
# Can also be run manually after a git pull:
#   sudo ./install/post-update.sh               # migrates, then restarts services
#   sudo ./install/post-update.sh --no-restart  # migrates only (deploy.sh restarts itself)

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
BASE_DIR="$(dirname "$SCRIPT_DIR")"

# SUDO_USER is set by sudo; fall back to the owner of the base directory
SERVICE_USER="${SUDO_USER:-$(stat -c '%U' "$BASE_DIR")}"
SERVICE_HOME=$(getent passwd "$SERVICE_USER" | cut -d: -f6)
SERVICE_UID=$(id -u "$SERVICE_USER")

log() { echo "[post-update] $*"; }

RESTART_SERVICES=1
for arg in "$@"; do
    case "$arg" in
        --no-restart) RESTART_SERVICES=0 ;;
        *) echo "[post-update] unknown argument: $arg" >&2; exit 2 ;;
    esac
done

log "Starting (base=$BASE_DIR, user=$SERVICE_USER)"

# ── 1. Refresh installed systemd service files ───────────────────────────────
# OTA rsync only updates ~/beosound5c/services/system/ templates. This step
# re-stamps any already-installed service into /etc/systemd/system/ so that
# changes (e.g. port, capabilities, env vars) take effect on next restart.
TEMPLATE_DIR="$BASE_DIR/services/system"
SYSTEMD_DIR="/etc/systemd/system"
CHANGED=0

for template in "$TEMPLATE_DIR"/beo-*.service; do
    svc="$(basename "$template")"
    target="$SYSTEMD_DIR/$svc"
    [ -f "$target" ] || continue   # don't install new services — that's install.sh's job

    new=$(sed \
        -e "s|__USER__|$SERVICE_USER|g" \
        -e "s|__HOME__|$SERVICE_HOME|g" \
        -e "s|__UID__|$SERVICE_UID|g" \
        "$template")

    if [ "$(cat "$target")" != "$new" ]; then
        echo "$new" > "$target"
        log "Updated $svc"
        CHANGED=$((CHANGED + 1))
    fi
done

[ "$CHANGED" -gt 0 ] && log "$CHANGED service file(s) updated" || log "Service files unchanged"

# ── 2. Sudoers ────────────────────────────────────────────────────────────────
SUDOERS_FILE="/etc/sudoers.d/beosound5c"
POST_UPDATE_PATH="$BASE_DIR/install/post-update.sh"

# Stage in a private root-owned mktemp file (mode 600) under /run — NOT a
# fixed /tmp path, which a local process could swap between the visudo
# check and the install (TOCTOU).
SUDOERS_TMP=$(mktemp /run/beo-sudoers.XXXXXX)
cat > "$SUDOERS_TMP" << EOF
# BeoSound 5c — UI kiosk and config management
$SERVICE_USER ALL=(ALL) NOPASSWD: /usr/bin/pkill, /usr/bin/fbi, /usr/bin/plymouth, /sbin/reboot, /usr/sbin/reboot
$SERVICE_USER ALL=(ALL) NOPASSWD: /usr/bin/tee /etc/beosound5c/config.json
$SERVICE_USER ALL=(ALL) NOPASSWD: /bin/systemctl restart beo-*
$SERVICE_USER ALL=(ALL) NOPASSWD: /bin/systemctl stop beo-*
$SERVICE_USER ALL=(ALL) NOPASSWD: /bin/systemctl start beo-*
$SERVICE_USER ALL=(ALL) NOPASSWD: $POST_UPDATE_PATH
$SERVICE_USER ALL=(ALL) NOPASSWD: /bin/bash $BASE_DIR/services/system/reconcile-services.sh
# USB source: mount/release external music drives (BM5 + auto-detected)
$SERVICE_USER ALL=(ALL) NOPASSWD: /usr/bin/mount, /usr/bin/umount
$SERVICE_USER ALL=(ALL) NOPASSWD: /usr/bin/mkdir -p /media/beo-usb/*, /usr/bin/mkdir -p /mnt/beo-usb-auto, /usr/bin/rmdir /media/beo-usb/*
EOF

visudo -c -f "$SUDOERS_TMP"
install -m 440 -o root -g root "$SUDOERS_TMP" "$SUDOERS_FILE"
rm "$SUDOERS_TMP"
log "Sudoers updated"

# ── 2b. Service-writable state files ─────────────────────────────────────────
# Token/state files under /etc/beosound5c must stay owned by the service
# user. A root-run script (sudo fetch.py, manual auth flow) can rewrite one
# as root:root, after which every token refresh fails with EACCES — and once
# the service restarts it can't even read its credentials (Church, Jul 2026).
# Self-heal ownership on every update.
CONFIG_DIR="/etc/beosound5c"
if [ -d "$CONFIG_DIR" ]; then
    OWNER_FIXED=0
    for f in "$CONFIG_DIR"/*_tokens.json "$CONFIG_DIR"/*_tokens.json.lock \
             "$CONFIG_DIR"/*_last_played.json "$CONFIG_DIR"/*_last_station.json \
             "$CONFIG_DIR"/*_favourites.json "$CONFIG_DIR"/config.json; do
        [ -e "$f" ] || continue
        if [ "$(stat -c '%U' "$f")" != "$SERVICE_USER" ]; then
            chown "$SERVICE_USER:$SERVICE_USER" "$f"
            log "Fixed ownership: $f"
            OWNER_FIXED=$((OWNER_FIXED + 1))
        fi
    done
    if [ "$OWNER_FIXED" -eq 0 ]; then
        log "State file ownership OK"
    fi
fi

# ── 3. PipeWire tone filter-chain ────────────────────────────────────────────
# Keep /etc/pipewire/filter-chain.conf.d/53-beosound5c-tone.conf in sync
# with the copy in the repo. If it changed, bounce the user's
# filter-chain.service so the new node definition is picked up.  Does NOT
# restart pipewire itself — that would cut active playback.
TONE_SRC="$BASE_DIR/install/configs/53-beosound5c-tone.conf"
TONE_DEST="/etc/pipewire/filter-chain.conf.d/53-beosound5c-tone.conf"
if [ -f "$TONE_SRC" ]; then
    mkdir -p "$(dirname "$TONE_DEST")"
    if ! cmp -s "$TONE_SRC" "$TONE_DEST"; then
        install -m 0644 "$TONE_SRC" "$TONE_DEST"
        log "Installed $(basename "$TONE_DEST")"
        # User-session systemctl needs XDG_RUNTIME_DIR + dbus socket
        if sudo -u "$SERVICE_USER" \
               XDG_RUNTIME_DIR="/run/user/$SERVICE_UID" \
               DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$SERVICE_UID/bus" \
               systemctl --user restart filter-chain.service 2>/dev/null; then
            log "filter-chain.service restarted"
        else
            log "filter-chain.service restart skipped (no user session yet — will load on next login)"
        fi
    else
        log "Tone filter-chain already up to date"
    fi
fi

# ── 4. daemon-reload (picks up any service file changes from step 1) ─────────
systemctl daemon-reload
log "daemon-reload done"

# ── 5. Python packages ───────────────────────────────────────────────────────
REQUIREMENTS="$BASE_DIR/install/requirements.txt"
if [ -f "$REQUIREMENTS" ]; then
    pip3 install -r "$REQUIREMENTS" -q --break-system-packages 2>/dev/null \
        || pip3 install -r "$REQUIREMENTS" -q
    log "pip packages up to date"
fi

# ── 6. yt-dlp (music video feature) ──────────────────────────────────────────
# Devices installed before v0.9.1 carry either the apt yt-dlp (stale — broken
# by YouTube's player changes) or the PyInstaller standalone (leaks its ~70MB
# /tmp extraction on every killed run, eventually filling the sd-hardening
# tmpfs and breaking the feature). Switch the fleet to the pip package: runs
# in place (no /tmp extraction), always current from PyPI. Also install the
# daily self-update timer from install/modules/ytdlp.sh. Failure-tolerant —
# a PyPI hiccup must not abort the OTA update.
YTDLP_BIN="/usr/local/bin/yt-dlp"
# The standalone is >20MB; pip's entry point is a tiny script. Remove the
# legacy standalone so pip's entry point takes over.
if [ -f "$YTDLP_BIN" ] && [ "$(stat -c %s "$YTDLP_BIN" 2>/dev/null || echo 0)" -gt 1000000 ]; then
    rm -f "$YTDLP_BIN"
    log "Removed legacy standalone yt-dlp binary"
fi
if pip3 install -U -q --ignore-installed --break-system-packages "yt-dlp[default]" 2>/dev/null \
        || pip3 install -U -q --ignore-installed "yt-dlp[default]" 2>/dev/null; then
    log "yt-dlp up to date: $(yt-dlp --version 2>/dev/null || echo '?')"
else
    log "yt-dlp pip install failed — will retry on next update"
fi
# JS runtime for YouTube player solving (see install/modules/ytdlp.sh).
# No armv7 build — those devices keep using yt-dlp's fallback clients.
if ! command -v deno >/dev/null 2>&1; then
    DENO_ASSET=""
    case "$(uname -m)" in
        aarch64) DENO_ASSET="deno-aarch64-unknown-linux-gnu.zip" ;;
        x86_64)  DENO_ASSET="deno-x86_64-unknown-linux-gnu.zip" ;;
    esac
    if [ -n "$DENO_ASSET" ]; then
        # `|| true`-style guards throughout: this whole step must never abort
        # the OTA update (set -e is active) — a missing download or changed
        # zip layout just means yt-dlp keeps using its fallback clients.
        DENO_TMP=$(mktemp -d || true)
        if [ -n "$DENO_TMP" ] \
                && curl -fsSL --max-time 300 \
                "https://github.com/denoland/deno/releases/latest/download/$DENO_ASSET" \
                -o "$DENO_TMP/deno.zip" 2>/dev/null \
                && python3 -m zipfile -e "$DENO_TMP/deno.zip" "$DENO_TMP" 2>/dev/null \
                && install -m 755 "$DENO_TMP/deno" /usr/local/bin/deno 2>/dev/null; then
            log "deno installed (yt-dlp JS runtime)"
        else
            log "deno install failed — yt-dlp will use fallback clients"
        fi
        rm -rf "$DENO_TMP"
    fi
fi

# Rewritten when missing, when the service predates the pip install, or when
# the timer still runs weekly (pre-v0.9.7) — a YouTube breakage that yt-dlp
# has already fixed shouldn't wait up to a week for the next run.
if [ ! -f /etc/systemd/system/beo-ytdlp-update.timer ] \
        || ! grep -q 'pip3 install' /etc/systemd/system/beo-ytdlp-update.service 2>/dev/null \
        || ! grep -q 'OnCalendar=daily' /etc/systemd/system/beo-ytdlp-update.timer 2>/dev/null; then
    cat > /etc/systemd/system/beo-ytdlp-update.service << 'EOF'
[Unit]
Description=BeoSound 5c — update yt-dlp (music video)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/bin/bash -c 'pip3 install -U -q --ignore-installed --break-system-packages "yt-dlp[default]" || pip3 install -U -q --ignore-installed "yt-dlp[default]"'
EOF
    cat > /etc/systemd/system/beo-ytdlp-update.timer << 'EOF'
[Unit]
Description=BeoSound 5c — daily yt-dlp update

[Timer]
OnCalendar=daily
Persistent=true
RandomizedDelaySec=1h

[Install]
WantedBy=timers.target
EOF
    systemctl daemon-reload
    systemctl enable --now beo-ytdlp-update.timer >/dev/null 2>&1 \
        && log "yt-dlp daily update timer installed" \
        || log "could not enable yt-dlp update timer"
fi

# ── Hand secrets.env to the service user ──────────────────────────────────────
# beo-input writes credentials entered in the web setup UI directly to this
# file now (services/input.py:_write_secrets_sync). Older installs left it
# root-owned, where the write silently failed unless the distro happened to
# grant the user blanket NOPASSWD sudo. systemd reads EnvironmentFile as root,
# so ownership by the service user costs nothing.
SECRETS_ENV="/etc/beosound5c/secrets.env"
if [ -f "$SECRETS_ENV" ]; then
    if [ "$(stat -c '%U' "$SECRETS_ENV")" != "$SERVICE_USER" ]; then
        chown "$SERVICE_USER:$SERVICE_USER" "$SECRETS_ENV"
        log "secrets.env now owned by $SERVICE_USER"
    fi
    chmod 600 "$SECRETS_ENV"
fi

# ── Mark pre-web-setup devices as already set up ──────────────────────────────
# The startup beacon now waits for `setup_complete` so a fresh install never
# pings before its owner has seen the telemetry toggle (services/lib/beacon.py).
# Devices configured before that flag existed have no key at all — they were
# set up by hand, so record that instead of going quiet. A config that says
# false explicitly is a fresh install still awaiting setup: leave it alone.
CONFIG_JSON="/etc/beosound5c/config.json"
if [ -f "$CONFIG_JSON" ]; then
    python3 - "$CONFIG_JSON" << 'PYEOF' && log "setup_complete migration checked"
import json
import os
import sys
import tempfile

path = sys.argv[1]
try:
    with open(path) as f:
        config = json.load(f)
except (OSError, ValueError) as e:
    print(f"[post-update] could not read {path}: {e}")
    sys.exit(0)

if not isinstance(config, dict) or 'setup_complete' in config:
    sys.exit(0)

config['setup_complete'] = True
directory = os.path.dirname(path)
fd, tmp = tempfile.mkstemp(dir=directory, prefix='.config.json.')
try:
    with os.fdopen(fd, 'w') as f:
        json.dump(config, f, indent=2, ensure_ascii=False)
        f.write('\n')
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    print('[post-update] marked existing config as setup_complete')
except Exception:
    os.unlink(tmp)
    raise
PYEOF
fi

# ── Remove the guest Samba share older installs created ──────────────────────
# See install/modules/samba-cleanup.sh — no-op once it has run.
if [ -x "$BASE_DIR/install/modules/samba-cleanup.sh" ]; then
    bash "$BASE_DIR/install/modules/samba-cleanup.sh" || log "samba cleanup failed (non-fatal)"
fi

# ── Remove the retired remote-support command ────────────────────────────────
# Installs up to v0.14.0 put it there. Tailscale itself is left alone: the
# owner may be using it for their own access.
rm -f /usr/local/bin/bs5c-support

# ── Keep a remote's power key from shutting the Pi down ─────────────────────
# See install/modules/logind-power-keys.sh — no-op once it has run.
if [ -x "$BASE_DIR/install/modules/logind-power-keys.sh" ]; then
    bash "$BASE_DIR/install/modules/logind-power-keys.sh" || log "logind power-key setup failed (non-fatal)"
fi

# ── Restart services ─────────────────────────────────────────────────────────
# Runs in a transient systemd unit, NOT in this process: the OTA updater
# calls us from inside beo-input, whose cgroup we share, so we would be
# killed the moment beo-input restarts — and `systemctl restart a b c`
# issues its jobs one at a time, which is how every update before v0.10.1
# silently left the router, player and sources on the old code. The delay
# lets an updater older than v0.10.1 finish its own partial restart first,
# so the two never run at once. Last step on purpose: if scheduling fails
# we exit non-zero and input.py falls back to restarting in-process.
# The unit name must NOT match beo-*: every restart path lists active
# beo-*.service units, and a unit that restarts itself loops forever.
if [ "$RESTART_SERVICES" -eq 1 ]; then
    systemd-run --quiet --collect --unit "bs5c-update-restart-$$" \
        /bin/bash "$BASE_DIR/services/system/restart-services.sh" 10
    log "Service restart scheduled (in 10 s, via restart-services.sh)"
fi

log "Done"
