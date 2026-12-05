<!--
SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>

SPDX-License-Identifier: BSD-3-Clause
-->

# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A player for read-along books with cassette tapes, plus a cijoe pipeline that bakes it into a Raspberry Pi 4 OS image that boots into the player. The tech base is copied from the sibling `smashinabox` repository (smashbox) and keeps its layout:

- `readalongbox.py`: the pygame app, a single file.
- `tools/readalongbox_import.py`: host-side tool that turns a digitized tape side into a book directory; it finds the page-turn chimes by correlating a reference chime against the recording.
- `tools/make_demo_book.py`: synthetic recording, chime and page images, used by `make demo` and the tests.
- `tasks/` + `configs/` + `scripts/` + `rootfs/`: the cijoe workflow that turns RPi OS Lite arm64 into the kiosk image.

The books are digitized recordings and scans of published books. They must never be committed or put into the image: they live on a USB stick labelled `READALONG`, mounted read-only at `/media/readalong`. The label is not `READALONGBOX` because FAT32 and exFAT labels hold at most 11 characters. `/books/` is in `.gitignore` for local testing.

The hardware is a Pi 4, a speaker on the 3.5 mm jack, an ACR122U RFID reader on USB, the USB stick, a Stream Deck Mini (or a PaPiRus e-ink HAT, or lit arcade buttons on GPIO with a ULN2803 driving their lamps), and optionally an HDMI monitor and a USB keyboard.

## Commands

```
make venv PY=python3.13   # .venv with pygame, numpy, ruff, pytest; pyscard if it builds
make demo                 # synthetic book into books/demo, through readalongbox_import.py
make run                  # windowed (READALONGBOX_WINDOWED=1)
make lint                 # ruff over readalongbox.py scripts tests tools
make test                 # pytest under SDL dummy drivers
make image                # cijoe -> ~/system_imaging/disk/readalongbox-rpi-arm64.img.gz
```

Runtime env vars: `READALONGBOX_HEADLESS`, `READALONGBOX_DECK_TRANSPORT`, `READALONGBOX_WINDOWED`, `READALONGBOX_BOOKS_DIR` (os.pathsep-separated, replaces the default roots), `READALONGBOX_LOGICAL_HEIGHT` (default 1080), `READALONGBOX_AUDIO_DEVICE`, `READALONGBOX_AUDIO_BUFFER` (default 2048).

## App structure (`readalongbox.py`)

Module-level functions hold everything that can be tested without a display: `load_book` (parses and validates `book.toml`, raising `BookError`), `load_library` (also reports a tag claimed by two books), `page_at`, `tag_action`, `uid_from_response`, `pick_audio_device`. `Readalongbox` owns the window, input and drawing; `Readalongbox(headless=True)` skips the display entirely and is constructible in tests.

A book is one recording plus `turns`, the onset times of the chimes. Page `i` shows from `turns[i-1]`. With `pages` (scans, exactly `len(turns) + 1`), the screen crossfades to the scan at each turn; without them it shows the cover and a page counter.

`Playback` streams the recording with `pygame.mixer.music`, which can start at an offset for Ogg and MP3; WAV could not on Bookworm's SDL_mixer and is untried on Trixie's, hence `AUDIO_EXTS`. The position is `offset + mixer.music.get_pos()`, because `get_pos()` counts from the last `play()`. When the file does not load, the position follows the wall clock, which the headless tests rely on (their audio files are empty).

`TagReader` is a daemon thread polling the first PC/SC reader with the `FF CA 00 00 00` Get UID APDU and queueing each newly placed UID. Lifting a book off the reader does nothing. `tag_action` decides: another book opens, the playing book's tag toggles pause, an unknown tag plays a two-tone sound.

Control panels share one interface: they put button names ("play", "prev", "next", "stop") on `Readalongbox.presses`, and `show(states, book, page)` updates them from `led_states`. `handle_button` maps the names onto the keyboard handlers via `BUTTON_KEYS`, and on the shelf only with a display. `StreamDeckPanel` (the intended one) draws icons, the cover and the page number on a Stream Deck Mini (`DECK_KEYS`), redraws only keys whose content changed, and reconnects every `RETRY_SECONDS` after an unplug; the tests run it on the streamdeck library's dummy transport (`READALONGBOX_DECK_TRANSPORT=dummy` does the same for the app). The venv pins `streamdeck==0.9.1`, the version Trixie packages, so tests exercise the API the Pi has. `ButtonPanel` drives arcade buttons and lamps on GPIO with gpiozero (`BUTTONS`); the tests use gpiozero's `MockFactory`. `PapirusPanel` is the Stream Deck's control row on a Pi Supply PaPiRus ePaper HAT (2.7" panel): its buttons (`PAPIRUS_BUTTONS`) and, on the e-ink panel, the icons, cover and page number, drawn into the repaper driver's framebuffer; it redraws on every change and every press, inverts the frame because the driver shows XRGB white as black on this panel, and finds a framebuffer that appears late every `RETRY_SECONDS`. The HAT pulls its button lines up and a press pulls them low; on the test board presses registered with the Pi's pull-down and not with its pull-up, so the buttons are `DigitalInputDevice`s with `pull_up=False` and a press is a deactivation. When `/proc/device-tree/hat/product` names the HAT, the app adds `PapirusPanel` and leaves out `ButtonPanel`, since the HAT uses GPIO 23 and 26. A panel whose hardware or library is missing reports that in the supervisor panel and the app runs on.

Supervisor gate as in smashbox: hold the top-left corner or type `iddqd`. Do not block `TEXTINPUT`/`TEXTEDITING` events; on Bookworm's pygame 2.1 that left `KEYDOWN.unicode` empty in smashbox, and the image now has Trixie's pygame 2.6.1, where it has not been tried.

## Chime detection (`tools/readalongbox_import.py`)

Features are log band energies (24 log-spaced bands, 300 to 7000 Hz, 16 ms hop). Each band is whitened by the recording's median and spread, and only the top `CHIME_BAND_FRACTION` of bands where the reference stands out take part, so the narration and music inside a reference cut from the tape do not match narration elsewhere. The score is the Pearson correlation per frame; peaks above `--threshold` (0.5) at least `--min-gap` seconds apart are turns. On the synthetic tests the chimes score about 0.99 and nothing else above 0.25; real tapes have not been tried yet.

## Image build pipeline

As in smashbox, `scripts/rpi_image_customize.py` downloads the pinned RPi OS Lite (Trixie here; smashbox is on Bookworm), grows it, loop-mounts it, copies `rootfs/` and `readalongbox.py`, edits `config.txt`/`cmdline.txt`, and runs an install script in a qemu-aarch64 chroot. Readalongbox-specific parts:

- `APT_PACKAGES` adds `pcscd libccid python3-pyscard polkitd python3-gpiozero python3-lgpio python3-elgato-streamdeck python3-pil`; `rootfs/etc/udev/rules.d/70-readalongbox-streamdeck.rules` gives `plugdev` the deck; the install script enables `pcscd.socket` and adds the kiosk user to `gpio`.
- `rootfs/etc/modprobe.d/readalongbox-no-nfc.conf` blacklists `pn533_usb`, which would claim the ACR122U before pcscd.
- `rootfs/etc/polkit-1/rules.d/50-readalongbox-pcsc.rules` lets user `readalongbox` use pcscd.
- `readalongbox-papirus.service` runs `rootfs/usr/local/sbin/readalongbox-papirus`, which loads the `papirus` overlay (`panel=e2271cs021`) only when the HAT's EEPROM names a PaPiRus, unbinds fbcon when the e-ink panel is fb0, and removes the overlay at shutdown. It runs after plymouth quits and before `getty@tty1`, and is ordered against the shutdown splashes, because plymouthd draws on the e-ink DRM device too (a shutdown with the overlay loaded left a plymouthd backtrace on the panel). `rootfs/etc/udev/rules.d/70-readalongbox-papirus.rules` gives `video` the framebuffer. The overlay is not in `config.txt` because it claims GPIO 23, the arcade stop switch.
- `FSTAB_LINE` (`LABEL=READALONG ... ro,noauto,nofail`) plus `rootfs/etc/udev/rules.d/99-readalongbox-usb.rules`, which starts `media-readalong.mount` when the stick appears.

### Kiosk boot story (load-bearing, don't break)

`getty@tty1` autologins `readalongbox`; `.bash_profile` checks `/sys/class/drm/card*-HDMI-A-*/status`. With a monitor it runs `startx /opt/readalongbox/start.sh`; without one it runs `start.sh` directly with `READALONGBOX_HEADLESS=1`. Either way it runs without `exec`, so the log tail shows on tty1 when the app exits. The profile then exits the login shell, so getty logs in again and the player restarts. The tty1 single-owner invariant from smashbox holds: `userconfig.service` is masked. The image is Pi OS Trixie Lite, which configures first boot with cloud-init; its default config would lock the `pi` user's password and set the hostname, so the install script disables cloud-init and the build removes its seed files (`CLOUD_INIT_SEEDS`) from the boot partition. Audio is jack-only at -10 dB (`start.sh`), HDMI audio is off (`vc4-kms-v3d,noaudio`), and `snd_usb_audio` is blocked. A monitor plugged in after a headless boot is not picked up until the app restarts.

`.github/workflows/image.yml` builds on pushes that touch the image inputs and releases on `v*` tags, as in smashbox.
