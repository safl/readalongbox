# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: BSD-3-Clause

# Auto-launch readalongbox when this user lands on tty1 via getty
# autologin. Other ttys / SSH drop straight to a shell so debugging is
# easy.

# True when a monitor is plugged into either HDMI port. The vc4 KMS
# driver reports the real connector state; without a monitor, X may not
# start at all, so the app then runs headless with no X.
hdmi_connected() {
    for status in /sys/class/drm/card*-HDMI-A-*/status; do
        [ "$(cat "$status" 2>/dev/null)" = "connected" ] && return 0
    done
    return 1
}

if [ -z "${DISPLAY:-}" ] && [ "$(tty)" = "/dev/tty1" ]; then
    # Ctrl+C would abandon this profile, the exit below included, and
    # leave a prompt. The player inherits the ignored SIGINT, so Ctrl+C
    # on a keyboard does not end it either.
    trap '' INT
    # Run the app without exec, so when it exits we can show the tail of
    # the log on screen before getty respawns us. Otherwise the loop is
    # invisible and looks like a boot failure.
    if hdmi_connected; then
        startx /opt/readalongbox/start.sh -- vt1 -nocursor
        rc=$?
        pause=60
    else
        READALONGBOX_HEADLESS=1 /opt/readalongbox/start.sh
        rc=$?
        pause=5  # nobody can read the screen; get the player back soon
    fi

    clear
    echo "==== readalongbox exited (rc=$rc) at $(date) ===="
    echo
    if [ -f "$HOME/readalongbox.log" ]; then
        echo "----- ~/readalongbox.log (last 40 lines) -----"
        tail -n 40 "$HOME/readalongbox.log"
    else
        echo "(no ~/readalongbox.log found)"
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
