.. SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
..
.. SPDX-License-Identifier: BSD-3-Clause

.. _sec-readalongbox:

readalongbox
============

**readalongbox** plays read-along books that came with a cassette tape, and
whole tapes as audiobooks. Each tape is digitized once. In a read-along book,
the page-turn chime that the tape sounds at every page is found in the
recording, so the player knows which page is read; a child reads along in
the printed book. See :ref:`sec-books` for making a book from a tape.

Placing a book or a card on the RFID reader plays its recording at once.
Placing the open book's tag again starts it if it is paused, and does
nothing while it plays. A tag that no book lists plays a short two-tone
sound. An audiobook continues where it was left, a few seconds before; a
read-along book starts from its first page.

The box needs no monitor. Sound goes out the 3.5 mm jack to a powered
speaker, the tags are read with an ACR122U or ACR1552 USB reader through
pcscd, and a Stream Deck Mini shows the cover and the page and takes the
presses. With a monitor attached, the player also shows a shelf of covers
and, while a book plays, either the scanned page, turned at each chime, or
the cover with a page counter. A PaPiRus e-ink HAT or arcade buttons on
GPIO work as control panels too.

The books are not in the repository and not in the image. They are
recordings and scans of published books, so they live on a USB stick
labelled ``READALONG``, which the image mounts read-only at
``/media/readalong``.

.. _sec-readalongbox-deck:

Stream Deck
-----------

A Stream Deck Mini on USB is the control panel. Its six keys are laid out:

.. code-block:: text

   [ play ] [ quieter ] [ louder ]
   [ page ] [ prev    ] [ next   ]

The book's cover is spread across the four keys on the right, each marked
in its outer corner with a minus, a plus, or a previous or next symbol. In
a book of one page or chapter, the bottom two keys play and pause instead.
The play key shows pause while a book plays, and pulses while it is
paused. A key is grayed out when pressing it would do nothing, such as
louder at the loudest step or next on the last page.

The volume moves in 6 dB steps from -42 dB to 0 dB below the jack's level,
and the app starts at -18 dB. While a book is paused, each press plays a
short tone at the new volume.

A deck plugged in after start is found within five seconds. The key layout
is ``DECK_KEYS`` in ``apps/readalongbox/readalongbox.py``.

PaPiRus e-ink HAT
-----------------

A Pi Supply PaPiRus ePaper HAT with the 2.7" panel works as the Stream
Deck's control row. With the box turned so that the HAT's four buttons are
on top, they are, left to right, stop, prev, play and next, and the panel
shows each button's icon below it, then the cover and page number. Every
press redraws the panel with the pressed button's icon inverted; a redraw
takes a few seconds.

The image loads the HAT's overlay, ``papirus`` with ``panel=e2271cs021``,
only when the HAT's EEPROM names a PaPiRus, from ``kiosk-papirus.service``.
The HAT uses GPIO 23 and 26, which the arcade buttons use too, so the
arcade buttons are off while the HAT is fitted. The pins and the buttons'
positions on the panel are set in ``PAPIRUS_BUTTONS`` in
``apps/readalongbox/readalongbox.py``.

Arcade buttons
--------------

Instead of, or as well as, the Stream Deck, four arcade buttons on the
Pi's GPIO pins play and pause, turn back a page, turn forward a page, and
stop. Each button's lamp is lit while pressing it does something, and the
play lamp blinks while a book is paused. The pins are set in ``BUTTONS`` in
``apps/readalongbox/readalongbox.py``:

======  =====================  ========================
Button  Switch NO terminal     Lamp, through the driver
======  =====================  ========================
play    GPIO17, header pin 11  GPIO5, header pin 29
prev    GPIO27, header pin 13  GPIO6, header pin 31
next    GPIO22, header pin 15  GPIO13, header pin 33
stop    GPIO23, header pin 16  GPIO26, header pin 37
======  =====================  ========================

Each microswitch's COM terminal goes to ground, for example header pin 14;
NC stays unconnected. A GPIO pin gives 3.3 V and a few milliamps, so it
cannot light a lamp itself. A ULN2803 driver chip switches all four: the
GPIO pins go to its inputs, its outputs to each lamp holder's negative
terminal, the holders' positive terminals to 5 V (header pin 2), and the
chip's GND to ground and COM to 5 V. This works only if the lamps are rated
5 V; 12 V lamps need a 12 V supply or replacement 5 V lamps. If a lamp stays
dark, turn it around in its holder, since the LED inside conducts one way
only.

Keyboard and supervisor panel
-----------------------------

With a keyboard, on the shelf, the arrow keys choose a book and Enter opens
it. While a book plays, Space pauses, the arrow keys move a page, and
Backspace returns to the shelf. Touch and mouse clicks work by screen
third: left, middle, right.

To reach the supervisor panel, hold the top-left corner for two seconds or
type ``iddqd``. It shows the library's errors and the last tag read, and it
rescans (``r``), mutes (``m``), toggles fullscreen (``f``) and quits
(``q``).
