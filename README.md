<!--
SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>

SPDX-License-Identifier: BSD-3-Clause
-->

# Readalongbox

A player for read-along books that came with a cassette tape. Each tape side
is digitized once, and the page-turn chime that the tape sounds at every page
is found in the recording automatically. Placing a book with an RFID tag on
the reader plays its tape, and the child reads along in the printed book.

With a monitor attached, the player also shows a shelf of covers and, while a
book plays, either the scanned page, turned at each chime, or the cover with a
page counter. Without a monitor it runs audio-only: a book's tag starts it,
the same tag again pauses and resumes it, and a tag that no book lists plays
a short two-tone sound. A Stream Deck Mini pauses, turns pages and stops,
and shows the cover and page number, with or without a monitor. A PaPiRus
e-ink HAT or arcade buttons on GPIO work as well.

The repository also builds a Raspberry Pi OS Trixie image for a Pi 4 that boots
straight into the player. Sound goes out the 3.5 mm jack to a powered
speaker, held at -10 dB, as in smashbox. The tags are read with an ACR122U
USB reader through pcscd.

The books themselves are not in this repository and not in the image. They
are recordings and scans of published books, so they live on a USB stick
labelled `READALONG`, which the image mounts read-only at `/media/readalong`.

## Stream Deck

A Stream Deck Mini on USB is the control panel. Its six keys are laid out:

```
[ cover ] [ page  ] [ stop ]
[ prev  ] [ play  ] [ next ]
```

The play key shows pause while a book plays, and blinks while it is paused.
Control keys are dimmed when pressing them would do nothing. A deck plugged
in after start is found within five seconds. The key layout is `DECK_KEYS`
in `readalongbox.py`.

## PaPiRus e-ink HAT

A Pi Supply PaPiRus ePaper HAT with the 2.7" panel works as the Stream
Deck's control row. With the box turned so that the HAT's four buttons are
on top, they are, left to right, stop, prev, play and next, and the panel
shows each button's icon below it, then the cover and page number. Every
press redraws the panel with the pressed button's icon inverted; a redraw
takes a few seconds.

The image loads the HAT's overlay, `papirus` with `panel=e2271cs021`, only
when the HAT's EEPROM names a PaPiRus, from
`readalongbox-papirus.service`. The HAT uses GPIO 23 and 26, which the
arcade buttons use too, so the arcade buttons are off while the HAT is
fitted. The pins and the buttons' positions on the panel are set in
`PAPIRUS_BUTTONS` in `readalongbox.py`.

## Arcade buttons

Instead of, or as well as, the Stream Deck, four arcade buttons on the Pi's GPIO pins play and pause, turn back a page,
turn forward a page, and stop. Each button's lamp is lit while pressing it
does something, and the play lamp blinks while a book is paused. The pins are
set in `BUTTONS` in `readalongbox.py`:

| Button | Switch NO terminal  | Lamp, through the driver |
|--------|---------------------|--------------------------|
| play   | GPIO17, header pin 11 | GPIO5, header pin 29   |
| prev   | GPIO27, header pin 13 | GPIO6, header pin 31   |
| next   | GPIO22, header pin 15 | GPIO13, header pin 33  |
| stop   | GPIO23, header pin 16 | GPIO26, header pin 37  |

Each microswitch's COM terminal goes to ground, for example header pin 14;
NC stays unconnected. A GPIO pin gives 3.3 V and a few milliamps, so it
cannot light a lamp itself. A ULN2803 driver chip switches all four: the GPIO
pins go to its inputs, its outputs to each lamp holder's negative terminal,
the holders' positive terminals to 5 V (header pin 2), and the chip's GND to
ground and COM to 5 V. This works only if the lamps are rated 5 V; 12 V lamps
need a 12 V supply or replacement 5 V lamps. If a lamp stays dark, turn it
around in its holder, since the LED inside conducts one way only.

## Running it on a desktop

```
make venv PY=python3.13
make demo             # a synthetic book in books/demo
make run              # windowed
```

pygame 2.6 has no wheel for Python 3.14; `uv python find 3.13` gives a path
for `PY` if no 3.13 is installed system-wide. `pyscard` is optional and needs
`libpcsclite-dev` to build; without it the player runs without RFID.

On the shelf, the arrow keys choose a book and Enter opens it. While a book
plays, Space pauses, the arrow keys move a page, and Backspace returns to the
shelf. Touch and mouse clicks work by screen third: left, middle, right. To
reach the supervisor panel, hold the top-left corner for two seconds or type
`iddqd`; it shows the library's errors and the last tag read, and it rescans
(`r`), mutes (`m`), toggles fullscreen (`f`) and quits (`q`).

## Adding a book

Record the side of the tape that has the page-turn signals to a WAV file with
any recorder, for example Audacity with the cassette deck on a line input.
Cut one chime out of that recording as the reference, check what it finds,
then write the book to the stick:

```
.venv/bin/python tools/readalongbox_import.py chime side-a.wav 41.2 42.4 chime.wav
.venv/bin/python tools/readalongbox_import.py turns side-a.wav chime.wav
.venv/bin/python tools/readalongbox_import.py book --title "The Title" \
    --audio side-a.wav --chime chime.wav --tag 04A1B2C3D4E5F6 \
    --out /path/to/READALONG/books/the-title
```

`--pages DIR` adds page scans, which must number one more than the turns
found; `--cover` adds a cover image. The tool needs ffmpeg. The tag's UID is
shown in the supervisor panel when the tag is placed on the Pi's reader, or
printed by `readalongbox_import.py tag` on a Linux host with pcscd and pyscard.
A book directory holds `book.toml`:

```toml
title = "The Title"
audio = "audio.ogg"
turns = [14.2, 41.0, 63.5]
cover = "cover.jpg"
pages = ["page-00.jpg", "page-01.jpg", "page-02.jpg", "page-03.jpg"]
tags = ["04A1B2C3D4E5F6"]
```

Only `audio` is required. Format the stick FAT32 or exFAT, label it
`READALONG`, and put the book directories under `books/`.

## Building the Raspberry Pi image

The build runs on Linux and needs `qemu-user-static binfmt-support sudo
parted losetup gzip xz-utils curl openssl e2fsprogs`, plus cijoe. On Ubuntu
26.04 and later, install `qemu-user-binfmt` instead of `qemu-user-static`:

```
make media-deps
make image
```

The image lands in `~/system_imaging/disk/readalongbox-rpi-arm64.img.gz`. The
rescue user `pi` gets the password set in `configs/rpi.toml`; change it
before building an image you hand to anyone.

GitHub builds the image on pushes that change what goes into it, and keeps
it for 7 days as the `readalongbox-rpi-arm64` artifact of the `image`
workflow run. To fetch the newest one:

```
gh run download --repo safl/readalongbox --name readalongbox-rpi-arm64
```

Pushing a `v*` tag also publishes the image as a GitHub Release.

## Development

```
make lint
make test
```

`CLAUDE.md` describes the structure and the boot sequence in more detail.

## License

BSD-3-Clause, see `LICENSE`.
