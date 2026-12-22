#!/bin/bash
# =============================================================================
# Stop systemd-logind from powering off the Pi on a remote's power key
# =============================================================================
# A paired BeoRemote One shows up as an input device ("BEORC Consumer
# Control") that can send KEY_POWER. systemd-logind watches every such device
# for system buttons, and its default is HandlePowerKey=poweroff.
#
# beo-bluetooth grabs the remote's input devices (EVIOCGRAB), but only about a
# second after they appear: the remote reconnects when a button wakes it, and
# a press in that window, or while beo-bluetooth restarts, reaches logind.
# Pressing OFF then shuts the whole Pi down instead of putting the BS5c in
# standby. Seen in the journal as
#   systemd-logind: Watching system buttons on /dev/input/event4 (BEORC Consumer Control)
#
# A BS5c has no keyboard whose power key should shut it down, so this drop-in
# tells logind to ignore the power, suspend, hibernate and reboot keys. OFF
# keeps working as standby: that is handled by beo-bluetooth and the router.
#
# Idempotent. logind is restarted only when the file changed (it has no
# reload on systemd 252); open sessions survive that.
#
# Run standalone as root (called by install.sh and post-update.sh):
#   sudo ./install/modules/logind-power-keys.sh
# =============================================================================

# Overridable so tests can run this against a temp directory (see
# tests/unit/python/test_logind_power_keys.py).
LOGIND_DROPIN_DIR="${LOGIND_DROPIN_DIR:-/etc/systemd/logind.conf.d}"
DROPIN="$LOGIND_DROPIN_DIR/beosound5c.conf"

log() { echo "[logind-power-keys] $*"; }

WANTED='# Installed by BeoSound 5c (install/modules/logind-power-keys.sh).
# A BeoRemote One sends KEY_POWER; without this logind powers off the Pi.
[Login]
HandlePowerKey=ignore
HandlePowerKeyLongPress=ignore
HandleSuspendKey=ignore
HandleHibernateKey=ignore
HandleRebootKey=ignore'

if [ -f "$DROPIN" ] && [ "$(cat "$DROPIN")" = "$WANTED" ]; then
    exit 0
fi

mkdir -p "$LOGIND_DROPIN_DIR"
printf '%s\n' "$WANTED" > "$DROPIN"
log "Wrote $DROPIN (power/suspend/reboot keys ignored)"

if systemctl is-active --quiet systemd-logind 2>/dev/null; then
    systemctl restart systemd-logind 2>/dev/null \
        && log "systemd-logind restarted" \
        || log "systemd-logind restart failed — takes effect after reboot"
fi
