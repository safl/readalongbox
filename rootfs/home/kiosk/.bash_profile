# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: BSD-3-Clause

# Start the kiosk app when this user lands on tty1 via getty autologin.
# Other ttys and SSH get a plain shell, for debugging.
#
# /etc/default/kiosk, written when the image is derived for an app, sets
# KIOSK_APP, the app under /opt, and KIOSK_HEADLESS_OK=1 for an app that
# runs without a monitor.

# True when a monitor is plugged into either HDMI port. The vc4 KMS
# driver reports the real connector state; without a monitor, X may not
# start at all.
hdmi_connected() {
    for status in /sys/class/drm/card*-HDMI-A-*/status; do
        [ "$(cat "$status" 2>/dev/null)" = "connected" ] && return 0
    done
    return 1
}

if [ -z "${DISPLAY:-}" ] && [ "$(tty)" = "/dev/tty1" ]; then
    # Ctrl+C would abandon this profile, the exit below included, and
    # leave a prompt. The app inherits the ignored SIGINT, so Ctrl+C on a
    # keyboard does not end it either.
    trap '' INT
    KIOSK_APP=
    KIOSK_HEADLESS_OK=0
    # shellcheck source=/dev/null
    . "${KIOSK_CONF:-/etc/default/kiosk}" 2>/dev/null
    # The root filesystem is read-only under a tmpfs overlay, so what the
    # app must remember goes on the state partition.
    state="${KIOSK_STATE:-/var/lib/kiosk}"
    if [ -d "$state" ] && [ -w "$state" ]; then
        export XDG_STATE_HOME="$state"
    fi
    log="$HOME/$KIOSK_APP.log"
    # Run the app without exec, so when it exits we can show the tail of
    # the log on screen before getty respawns us. Otherwise the loop is
    # invisible and looks like a boot failure.
    if [ -z "$KIOSK_APP" ]; then
        echo "No KIOSK_APP in /etc/default/kiosk; nothing to start."
        rc=1
        pause=60
    elif [ "$KIOSK_HEADLESS_OK" = 1 ] && ! hdmi_connected; then
        KIOSK_HEADLESS=1 "/opt/$KIOSK_APP/start.sh"
        rc=$?
        pause=5  # nobody can read the screen; get the app back soon
    else
        startx "/opt/$KIOSK_APP/start.sh" -- vt1 -nocursor
        rc=$?
        pause=60
    fi

    clear
    echo "==== $KIOSK_APP exited (rc=$rc) at $(date) ===="
    echo
    if [ -f "$log" ]; then
        echo "----- $log (last 40 lines) -----"
        tail -n 40 "$log"
    else
        echo "(no $log found)"
    fi
    echo
    if [ -f "$HOME/.local/share/xorg/Xorg.0.log" ]; then
        echo "----- Xorg.0.log (errors only) -----"
        grep -E '^\(EE\)|\(WW\)' "$HOME/.local/share/xorg/Xorg.0.log" | tail -n 20
    fi
    echo
    echo "==== Sleeping ${pause}s before getty respawns (Ctrl+Alt+F2 for rescue tty). ===="
    sleep "$pause"
    # Without this, bash goes on to a prompt and getty never respawns.
    exit "$rc"
fi
