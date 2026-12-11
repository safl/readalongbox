.. SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
..
.. SPDX-License-Identifier: BSD-3-Clause

.. _sec-smashbox:

smashbox
========

**smashbox** is a fullscreen keyboard smash toy for toddlers. Any key,
click or touch makes something colourful happen. Animal and instrument
keys follow their Danish first letter, so K is kat, ko and klaver, and F is
fugl, fløjte, frø and får. Games sit alongside free play: counting 1 to 9,
the alphabet, counting 1 to 30, whack-a-mole, and a pretend terminal.

The smashbox image boots straight into the app, so the Pi becomes a
dedicated toy rather than a computer. Nothing is set up by hand on the
device: the image is flashed and booted, and a parent reaches the settings
or the exit through a hidden supervisor panel.

The hardware in use is a Raspberry Pi 4 with a small HDMI monitor, a USB
keyboard and a powered speaker, all in a wooden backgammon case and run
from a 10000 mAh USB power bank. Every part is left in view, so the case
also shows what a computer is made of. Sound goes out the Pi's 3.5 mm jack
to the speaker, which takes its power from one of the Pi's USB ports. The
image switches HDMI audio off, because it never worked with the monitor,
and blocks USB audio, because it was flaky, so the jack is the only sound
output. The jack is held at -10 dB, which leaves the speaker's knob room to
adjust and limits how loud a toddler can turn it.

Supervisor panel
----------------

To leave smashbox, hold the top-left corner for about two seconds, or type
``iddqd``. The supervisor panel that opens switches theme (``t``), mute
(``m``), fullscreen (``f``) and game mode (``g``), resets the counter
(``r``), and quits (``q``). ``Esc`` goes back to the toy.

Outside the panel, Ctrl+G cycles the game and Ctrl+T the theme, and
Ctrl+<n> starts the n-th game and Shift+<n> picks the n-th theme.

PaPiRus e-ink HAT
-----------------

A Pi Supply PaPiRus ePaper HAT with the 2.7" panel gives a parent the
common controls without the supervisor panel. With the box turned so that
the HAT's four buttons are on top, they are, left to right, the next game,
the next theme, volume down and volume up, and the e-ink panel shows the
game, the theme, the volume and the box's IP address. The volume moves in
3 dB steps from -40 dB up to the -10 dB that ``start.sh`` sets, so it cannot
go louder than the cap. A redraw takes a few seconds. The image loads the
HAT's overlay, ``papirus`` with ``panel=e2271cs021``, only when the HAT's
EEPROM names a PaPiRus, from ``kiosk-papirus.service``. The pins and the
buttons' positions on the panel are set in ``PAPIRUS_BUTTONS`` in
``apps/smashbox/smashbox.py``.
