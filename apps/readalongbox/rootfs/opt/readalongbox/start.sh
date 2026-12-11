#!/bin/sh
# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: BSD-3-Clause

# App entrypoint, run as the X session or, with no monitor, directly with
# KIOSK_HEADLESS=1 by the kiosk user's .bash_profile. Plain POSIX
# redirection: dash, which is /bin/sh on Debian, has no process
# substitution.
# The .bash_profile reads the log and dumps it to tty1 after the app
# exits, so kiosk-side debugging is possible without SSH.
set -u

LOG="$HOME/readalongbox.log"
: > "$LOG"
exec >>"$LOG" 2>&1
set -x

echo "==== $(date --iso-8601=seconds) readalongbox starting ===="
echo "DISPLAY=${DISPLAY:-unset} WAYLAND_DISPLAY=${WAYLAND_DISPLAY:-unset}"
echo "uname:   $(uname -a)"
echo "python:  $(python3 --version 2>&1)"
echo "pygame:  $(python3 -c 'import pygame; print(pygame.version.ver, "SDL", ".".join(map(str, pygame.get_sdl_version())))' 2>&1)"
echo "user:    $(id)"
echo "tty:     $(tty 2>&1)"
echo "kbd:     $(ls -la /dev/input/by-path/*kbd* 2>&1)"
echo "rfid:    $(lsusb 2>/dev/null | grep -i -E "acr122|072f:" || echo none)"
echo "books:   $(ls /media/readalong/books 2>&1 | head -n 3)"
echo

if [ -n "${DISPLAY:-}" ]; then
    xset s off       || true
    xset s noblank   || true
    xset -dpms       || true
    if command -v unclutter >/dev/null 2>&1; then
        unclutter -idle 0 -root >/dev/null 2>&1 &
    fi
fi

# The first boot's alsactl init leaves the jack at -20 dB and alsa-restore
# keeps it there. Pin 0 dB, where the jack neither cuts nor amplifies: the
# app sets the volume below it with the deck's keys, VOLUME_DB, whose top
# step is the ceiling.
amixer -q -c Headphones sset PCM -- 0dB || true

export PYTHONUNBUFFERED=1
export READALONGBOX_HEADLESS="${KIOSK_HEADLESS:-0}"
python3 /opt/readalongbox/readalongbox.py
rc=$?

echo
echo "==== $(date --iso-8601=seconds) readalongbox exited rc=$rc ===="
exit "$rc"
