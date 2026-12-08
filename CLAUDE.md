<!--
SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>

SPDX-License-Identifier: BSD-3-Clause
-->
# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Two pygame kiosk apps for a Raspberry Pi 4, plus a cijoe pipeline that builds one Raspberry Pi OS Trixie image per app, each booting straight into its app. The repository started as readalongbox; smashbox, formerly its own repository, was merged in with its history.

- `apps/readalongbox/readalongbox.py`: a player for read-along books with cassette tapes. `apps/readalongbox/tools/readalongbox_import.py` turns a digitized tape side into a book directory by correlating a reference chime against the recording, or a whole tape without chimes into an audiobook, its sides joined into one recording; `apps/readalongbox/tools/make_demo_book.py` makes a synthetic book for `make demo` and the tests.
- `apps/smashbox/smashbox.py`: a fullscreen keyboard smash toy for toddlers, with recorded samples in `apps/smashbox/assets/sounds/`.
- `apps/<app>/rootfs/`: the files only that app needs, among them `/opt/<app>/start.sh`.
- `rootfs/`: the shared kiosk setup, generic and naming no app.
- `tasks/` + `configs/` + `scripts/`: the cijoe workflow.

The books are digitized recordings and scans of published books. They must never be committed or put into an image: they live on a USB stick labelled `READALONG`, mounted read-only at `/media/readalong`. The label is not `READALONGBOX` because FAT32 and exFAT labels hold at most 11 characters. `/books/` is in `.gitignore` for local testing.

The readalongbox hardware is a Pi 4, a speaker on the 3.5 mm jack, an ACR122U RFID reader on USB, the USB stick, a Stream Deck Mini (or a PaPiRus e-ink HAT, or lit arcade buttons on GPIO with a ULN2803 driving their lamps), and optionally an HDMI monitor and a USB keyboard. The smashbox hardware is a Pi 4, a small HDMI monitor, a USB keyboard and a USB-powered speaker on the jack, built into a wooden backgammon case run from a USB power bank, optionally with the PaPiRus HAT.

## Commands

```
make venv PY=python3.13   # .venv with pygame, numpy, gpiozero, pillow, streamdeck, ruff, pytest; pyscard if it builds
make run-smashbox         # windowed (SMASHBOX_WINDOWED=1)
make demo                 # synthetic book into books/demo, through readalongbox_import.py
make run-readalongbox     # windowed (READALONGBOX_WINDOWED=1)
make lint                 # ruff over apps scripts tests
make test                 # pytest under SDL dummy drivers
make image                # cijoe -> ~/system_imaging/disk/<app>-rpi-arm64.img.gz for each app
```

`pyproject.toml` puts `apps/smashbox` and `apps/readalongbox` on pytest's path. `tests/test_readalongbox.py` and `tests/test_import.py` cover readalongbox; `tests/test_smashbox.py` and `tests/test_games.py` cover smashbox, the latter constructing `Smashbox()` on SDL's `offscreen` driver with `SDL_RENDER_DRIVER=software`, since the CI runner has no GL; `tests/test_build_script.py` covers the build script, both rootfs trees and the profile. `.github/workflows/ci.yml` runs `make lint test` on pushes to main and on PRs.

Readalongbox env vars: `READALONGBOX_HEADLESS`, `READALONGBOX_DECK_TRANSPORT`, `READALONGBOX_WINDOWED`, `READALONGBOX_BOOKS_DIR` (os.pathsep-separated, replaces the default roots), `READALONGBOX_LOGICAL_HEIGHT` (default 1080), `READALONGBOX_AUDIO_DEVICE`, `READALONGBOX_AUDIO_BUFFER` (default 2048), `READALONGBOX_STATE_DIR` (where `bookmarks.json` is kept; default `$XDG_STATE_HOME/readalongbox`, else `~/.local/state/readalongbox`). Smashbox env vars: `SMASHBOX_WINDOWED`, `SMASHBOX_LOGICAL_HEIGHT` (default 1080), `SMASHBOX_AUDIO_DEVICE`, `SMASHBOX_AUDIO_BUFFER` (default 256), `SMASHBOX_SOUNDS_DIR`.

Both apps carry the repository's one version in `__version__`; `tests/test_build_script.py` fails when they differ, and the image workflow stamps a `v*` tag into both.

## Readalongbox (`apps/readalongbox/readalongbox.py`)

Module-level functions hold everything that can be tested without a display: `load_book` (parses and validates `book.toml`, raising `BookError`), `load_library` (also reports a tag claimed by two books), `page_at`, `tag_action`, `uid_from_response`, `pick_audio_device`. `Readalongbox` owns the window, input and drawing; `Readalongbox(headless=True)` skips the display entirely and is constructible in tests.

A book is one recording plus `turns`, the onset times of the chimes. Page `i` shows from `turns[i-1]`. With `pages` (scans, exactly `len(turns) + 1`), the screen crossfades to the scan at each turn; without them it shows the cover and a page counter. A book without turns is an audiobook (`Book.audiobook`), usually a whole tape with its own RFID card: the screen shows its cover and, when `book.toml` gives `duration`, a progress bar; the left and right keys skip `SKIP_SECS`. `Bookmarks` keeps where each audiobook was left, by directory name, in `bookmarks.json` under `state_dir()`, written on pause, on switching or closing, and every `BOOKMARK_SECS` while playing, since the box is usually stopped by pulling the plug; the file is replaced with fsync and rename. An audiobook opens `RESUME_REWIND_SECS` before its bookmark, and one played to the end loses its bookmark and starts from the top. Read-along books always start from the top.

`Playback` streams the recording with `pygame.mixer.music`, which can start at an offset for Ogg and MP3; WAV could not on Bookworm's SDL_mixer and is untried on Trixie's, hence `AUDIO_EXTS`. The position is `offset + mixer.music.get_pos()`, because `get_pos()` counts from the last `play()`. When the file does not load, the position follows the wall clock, which the headless tests rely on (their audio files are empty).

`TagReader` is a daemon thread polling the first PC/SC reader with the `FF CA 00 00 00` Get UID APDU and queueing each newly placed UID. Lifting a book off the reader does nothing. `tag_action` decides: another book opens, the playing book's tag toggles pause, an unknown tag plays a two-tone sound. A book opened by its tag opens paused on its first page (`Playback.start(paused=True)`) and waits for play, while one chosen on the shelf with play starts at once. A waiting book shows it: the play lamp blinks, the deck's play key pulses in brightness and size (`deck_pulse`), and the screen dims the page under a play symbol.

Control panels share one interface: they put button names ("play", "prev", "next", "stop", and the deck's "louder" and "quieter") on `Readalongbox.presses`, and `show(states, book, page, volume)` updates them from `led_states` and the volume step. `handle_button` maps the names onto the keyboard handlers via `BUTTON_KEYS`, and on the shelf only with a display. `StreamDeckPanel` (the intended one) is laid out for a child of three (`DECK_KEYS`): the book's cover, quieter and louder on the top row of a Stream Deck Mini, and play in the middle of the bottom row; paging and stop are left to the keyboard. Without a book every key is black. With one, only the keys that do something show anything and react, and the rest stay black: the cover (filling its key, or `deck_book_image` for a book without one) plays as the play key does, quieter and louder (`deck_volume_image`) step through `VOLUME_DB` and go black at either end, and a tone plays at the new volume while no book plays. The faces are glossy tiles (`deck_key_image`), drawn pressed in while held, at `DECK_SUPERSAMPLE` times their size and scaled down, since ImageDraw does not anti-alias, and cached. The panel redraws only keys whose content changed, and reconnects every `RETRY_SECONDS` after an unplug; the tests run it on the streamdeck library's dummy transport (`READALONGBOX_DECK_TRANSPORT=dummy` does the same for the app). The venv pins `streamdeck==0.9.1`, the version Trixie packages, so tests exercise the API the Pi has. `ButtonPanel` drives arcade buttons and lamps on GPIO with gpiozero (`BUTTONS`); the tests use gpiozero's `MockFactory`. `PapirusPanel` is the Stream Deck's control row on a Pi Supply PaPiRus ePaper HAT (2.7" panel): its buttons (`PAPIRUS_BUTTONS`) and, on the e-ink panel, the icons, cover and page number, drawn into the repaper driver's framebuffer and followed by `framebuffer_flush`, a forced mode set, because the driver draws on a mode set and not on `write()`; it redraws on every change and every press, inverts the frame because the driver shows XRGB white as black on this panel, and finds a framebuffer that appears late every `RETRY_SECONDS`. The HAT pulls its button lines up and a press pulls them low; on the test board presses registered with the Pi's pull-down and not with its pull-up, so the buttons are `DigitalInputDevice`s with `pull_up=False` and a press is a deactivation. When `/proc/device-tree/hat/product` names the HAT, the app adds `PapirusPanel` and leaves out `ButtonPanel`, since the HAT uses GPIO 23 and 26. A panel whose hardware or library is missing reports that in the supervisor panel and the app runs on.

Supervisor gate as in smashbox: hold the top-left corner or type `iddqd`. Do not block `TEXTINPUT`/`TEXTEDITING` events; on Bookworm's pygame 2.1 that left `KEYDOWN.unicode` empty in smashbox, and the image now has Trixie's pygame 2.6.1, where it has not been tried.

### Chime detection (`apps/readalongbox/tools/readalongbox_import.py`)

Features are log band energies (24 log-spaced bands, 300 to 7000 Hz, 16 ms hop). Each band is whitened by the recording's median and spread, and only the top `CHIME_BAND_FRACTION` of bands where the reference stands out take part, so the narration and music inside a reference cut from the tape do not match narration elsewhere. The score is the Pearson correlation per frame; peaks above `--threshold` (0.5) at least `--min-gap` seconds apart are turns. On the synthetic tests the chimes score about 0.99 and nothing else above 0.25; real tapes have not been tried yet.

## Smashbox (`apps/smashbox/smashbox.py`)

Single file, one class `Smashbox` that owns everything. Section banners (`# Themes`, `# Clip-art`, `# Audio`, `# Particles and floating letters`, `# Main app`) carve it into:

- **Themes** (`THEMES`, `THEME_ORDER`): pure data: bg gradient, palette, sprite shape, ambient style.
- **Theme casts** (`THEME_CAST`): the `pups` and `farm` themes also bring original characters, the puppies drawn by `_clip_pup_*` and the farm animals, each paired with its keyed sample, to the target games: in the sequence games each item hit is replaced on the strip by a character, in whack-a-mole a character pops out of its home (`_draw_mascot_home`, a doghouse or a mud puddle) below the target and flies off on a hit, a hit plays the sample of the character it brings in place of the chime, and the row-complete fanfare throws the cast's clips. The characters are the repository's own drawings; do not model them on characters from TV series or other published works.
- **Clip-art** (`_clip_*`, registered in `CLIPART_BUILDERS` with matching `CLIP_*` indices): sprites drawn from pygame primitives at any size. Intentional: no asset files, scales to 4K, no font/emoji dependency.
- **Sound synth** (`_make_piano`, `_make_swoosh`, `_make_bird`, ...): every fallback sound is generated from numpy arrays at startup via `_to_sound` (1.5 ms fade-in, 10 ms fade-out to mask truncated synth tails). Recorded samples in `apps/smashbox/assets/sounds/{animals,instruments,counts}/<basename>.{ogg,wav}` override the synth fallbacks at load time (see `_load_samples_by_basename`); the fallbacks live in `_make_keyed_fallbacks`. `counts/` holds optional spoken Danish digits and is not in the repo. Every recorded sample needs an entry in `apps/smashbox/assets/sounds/ATTRIBUTIONS.md`.
- **Key cycles** (`_KEY_CYCLES_TABLE`): animal/instrument keys are bound by their **Danish first letter** (F -> fugl/fløjte/frø/får, G -> guitar/gris, K -> kat/ko/klaver, X -> two xylofon samples, etc.). Keys with multiple items round-robin through them on each press. `_play_for_keydown` advances the per-key counter and returns the matching `clip_idx` so `burst` shows the paired sprite.
- **Rendering primitives**: `Particle`, `FloatingSprite`.
- **`Smashbox`** (~1500 lines): init, main loop, input, the game modes.

Six game modes cycled via the supervisor panel's `g` key (or the PaPiRus HAT's game button), tracked in `self.game_state`:

```
GAME_STATES = ("smash", "counting", "alphabet", "counting-30", "whack-a-mole", "shell")
```

In the game modes, only the correct next key is reactive; wrong keys / mouse / touch trigger a gentle shake + soft two-tone "nope" (`_trigger_nope`, debounced 0.30 s). `whack-a-mole` picks a random A-Z or 0-9 target each round; `counting` walks the Danish 1..9 sequence (no zero in the count) and shows a bottom-row 1..9 strip that fills from gray to green as each digit is hit (`_draw_count_row`). On hitting 9 the row reads all-green and a bigger fanfare (`_trigger_count_fanfare`: ring of 8 bursts around centre + 24 scattered bursts + opening chime/boom/pop chord + diatonic up-and-down piano run, spread across `COUNT_FANFARE_SECS` ≈ 4 s) plays. After the fanfare the target becomes **"0"**, the dedicated reset key, and the toddler has to press 0 to start a new row. `_count_pos` past the end is the "row complete, awaiting 0" sentinel; there's no auto-reset. 0 is not part of the count sequence, so pressing it during the count gets the same nope as any other wrong key. `SEQUENCES` holds the items of each sequence game and `SEQUENCE_RESET` its reset key. `alphabet` is the same game through A..Z, with a strip of three rows; its reset key is A, which also counts as the first letter of the new row. `counting-30` is the same game up to 30: a two-digit number is typed digit by digit (`count_press`, with the typed prefix in `_number_typed` and drawn green in the target), a wrong digit starts the number over, and a repeated first digit starts it again with that digit, so a double-tapped 1 on the way to 10 still counts, and the strip is three rows of ten (`count_row_layout`). `tests/test_games.py` plays the sequence games through `Smashbox` on SDL's `offscreen` driver with `SDL_RENDER_DRIVER=software`, so they need no GL (the CI runner has none). Post-hit target picking is **eager** in `_handle_game_keypress` (not lazy in `_tick_target`): toddler mashes used to advance from 1 to 4 because the OLD target stayed matchable in the ~16 ms gap between `_target_next_at` expiring and the next frame; eager pick closes that race. `shell` is a pretend terminal with no target: `Shell` holds its lines as spans (`(kind, value, fg, bg)`: text, a powerline arrow drawn as a triangle, or a clip) and what is being typed, and Enter prints the line back in rainbow colours, the clip-art and Danish word of each letter in `SHELL_WORDS`, and a progress bar that `Shell.tick` fills; `clear`, `ls`, `help`, `date` and `whoami` do what they say. `_draw_shell` draws it as panes with a tab bar and a status bar (`shell_layout`), caching the frame by the minute shown in its clock and the terminal text by `Shell.version`; every key still plays its keyed sound. Mode-specific branching lives inline in the update/draw/input methods (search `self.game_state` and `SEQUENCES`) rather than in subclasses.

### PaPiRus e-ink HAT

`PapirusPanel` drives a Pi Supply PaPiRus ePaper HAT (2.7" panel): its four buttons (`PAPIRUS_BUTTONS`: next game, next theme, volume down, volume up) are queued on `papirus_presses`, which `handle_papirus` reads every frame, calling `toggle_game_mode`, `cycle_theme` or `set_jack_volume`. The volume is the jack's `PCM` level, set with `amixer` in `VOLUME_STEP_DB` steps between `VOLUME_MIN_DB` and `VOLUME_MAX_DB`, the -10 dB cap that `start.sh` sets at every start. The e-ink panel shows the game, the theme, a volume bar and the IP address (`ip_address`, refreshed every `IP_SECONDS`), drawn with pygame into the repaper driver's framebuffer and followed by `framebuffer_flush`, a forced mode set, because the driver draws on a mode set and not on `write()`, inverted because the driver shows XRGB white as black on this panel, and redrawn only on change. The HAT pulls its button lines up and a press pulls them low; on the test board presses registered with the Pi's pull-down and not with its pull-up, so the buttons are `DigitalInputDevice`s with `pull_up=False` and a press is a deactivation. `Smashbox` creates the panel only when `/proc/device-tree/hat/product` names the HAT. The tests cover it with gpiozero's `MockFactory` and a fake sysfs.

### GPU pipeline

Uses `pygame._sdl2.video.Window` / `Renderer` / `Texture` rather than the classic `pygame.display.set_mode` surface. Surfaces are uploaded as Textures and drawn on the GPU. `renderer.logical_size` sets an internal render resolution which the GPU scales to the physical panel; this is how 4K is handled cheaply (cap logical height at 1080 by default). All hot-path `Texture.draw(dstrect=...)` and renderer `fill_rect/draw_rect` calls pass plain 4-tuples, not `pygame.Rect` instances, to avoid per-frame allocations.

### Audio

`pygame.mixer.pre_init` runs **before** `pygame.init()` (mandatory ordering). The app then enumerates devices with `pygame._sdl2.audio.get_audio_device_names`, picks the Pi's 3.5 mm jack (`JACK_HINTS` substring match), and `mixer.quit()` + `mixer.init(devicename=...)` to bind to it. Falls back to default device if the named device fails to open or this pygame build doesn't accept `devicename`. After init, the actual mixer sample rate is queried back via `pygame.mixer.get_init()` and the module-level `SAMPLE_RATE` is mutated to match; synth functions read it lazily, so the sound bank is built at whatever rate the device accepted (the jack takes the requested 44.1 kHz). 16 mixer channels, 256-sample buffer.

### Supervisor gate

Exit is gated behind either holding the top-left `CORNER_SIZE` corner for `CORNER_HOLD_SECONDS`, or typing `SUPERVISOR_WORD` ("iddqd"). Inside the panel: `t` theme, `m` mute, `f` fullscreen, `g` mode, `r` reset, `q` quit, `Esc` resume. Outside it, Ctrl+G cycles the game and Ctrl+T the theme (`SHORTCUTS`), and Ctrl+<n> starts the n-th game of `GAME_STATES` and Shift+<n> picks the n-th theme of `THEME_ORDER` (`NUMBER_KEYS`), so a grown-up switches without opening the panel; Shift with a number key therefore types no `!`, `@` and so on. **Do not** add `TEXTINPUT` / `TEXTEDITING` to the `pygame.event.set_blocked` list: on Bookworm's pygame 2.1.x, that has been observed to leave `KEYDOWN.unicode` empty and silently break the iddqd backdoor. The image now has Trixie's pygame 2.6.1, where it has not been tried.

## Image build pipeline

Linux-only build host. Needs `qemu-user-static binfmt-support sudo parted losetup gzip xz-utils curl openssl e2fsprogs`, plus cijoe via `make media-deps`. On Ubuntu 26.04 and later `qemu-user-static` is gone; install `qemu-user-binfmt`, whose `qemu-aarch64` is static and accepted by the script. Run as a normal user; the script `sudo`s for the loop mounts and the chroot.

`configs/rpi.toml` has `[kiosk]` (`pi_password`, `wifi_country`), one `[kiosk.apps.<name>]` table per app, which `load_apps` reads into `App` (`script`, `rootfs`, `copy`, `packages`, `fstab`, `units`, `headless_ok`, `gz_path`), and `[system-imaging.images.kiosk-rpi-arm64]` (the pinned source, the base image's raw path, its size, the gzip level).

`scripts/rpi_image_customize.py` builds in two stages, after nosi:

1. The bake, once: download and decompress the pinned Pi OS Lite, grow it, loop-mount it, copy the shared `rootfs/` and every app's rootfs, install each app's script as `/opt/<app>/<app>.py`, copy each app's `copy` trees, edit `config.txt` (the `kiosk.txt` fragment between `# kiosk begin/end` markers) and `cmdline.txt` (sentinel `kiosk-quiet`), remove the cloud-init seeds (`CLOUD_INIT_SEEDS`), and run the install script in a qemu-aarch64 chroot. The install script holds the union of the apps' `packages` and `fstab` lines, creates the `kiosk` user in `KIOSK_GROUPS`, and enables the shared units.
2. The derive, per app (`_derive`): `cp --sparse=always` the baked image, mount it, write `/etc/default/kiosk` (`KIOSK_APP`, `KIOSK_HEADLESS_OK`), run `systemctl --root=<mnt> enable` on the app's `units` from the host, write `boot/firmware/KIOSK-VERSION.txt` and `/opt/<app>/VERSION`, then gzip and write the sha256. A derive runs no chroot.

Every image therefore holds both apps' files and packages; only `/etc/default/kiosk` and the enabled units differ. A failed unmount fails the build (`_with_image`).

Shared parts (`rootfs/`):

- `kiosk-papirus.service` runs `/usr/local/sbin/kiosk-papirus`, which loads the `papirus` overlay (`panel=e2271cs021`) only when the HAT's EEPROM names a PaPiRus, unbinds fbcon when the e-ink panel is fb0, and removes the overlay at shutdown. It runs after plymouth quits and before `getty@tty1`, and is ordered against the shutdown splashes, because plymouthd draws on the e-ink DRM device too (a shutdown with the overlay loaded left a plymouthd backtrace on the panel). `70-kiosk-papirus.rules` gives `video` the framebuffer and puts the panel's DRM card on `seat-papirus`: Xorg probes only seat0's cards, and on seat0 it took the card through logind at start, and while logind held DRM master on it the kernel did not draw on the panel. `10-kiosk-no-gpu-screens.conf` sets `AutoAddGPU` off so X does not add the e-ink panel as a GPU screen when it appears later. The overlay is not in `config.txt` because it claims GPIO 23, readalongbox's arcade stop switch.
- `kiosk-wifi-unblock.service` sets the regulatory domain from `/etc/default/kiosk-wifi` and unblocks rfkill; without it wifi is soft-blocked on first boot.
- `kiosk-no-usb-audio.conf` blocks `snd_usb_audio`; `kiosk.txt` loads `vc4-kms-v3d,noaudio`, and the build comments out the stock overlay line so it loads once. Never put a `dtparam=` below that overlay line: it becomes an overlay parameter.

App parts: readalongbox's rootfs has `readalongbox-no-nfc.conf` (blacklists `pn533_usb`, which would claim the ACR122U before pcscd), `50-readalongbox-pcsc.rules` (polkit lets `kiosk` use pcscd), `70-readalongbox-streamdeck.rules`, and `99-readalongbox-usb.rules`, which starts `media-readalong.mount` when the stick appears; `pcscd.socket` is its unit. Smashbox's rootfs has `smashbox-cpu-perf.service`, its unit, which pins the cpufreq governor to `performance` so a toddler's first press is not a frame late.

### Kiosk boot story (load-bearing, don't break)

`getty@tty1` autologins `kiosk`. `/home/kiosk/.bash_profile`, on tty1 without `$DISPLAY`, ignores SIGINT, sources `/etc/default/kiosk` (`KIOSK_CONF` overrides the path for the tests), and runs `startx /opt/$KIOSK_APP/start.sh -- vt1 -nocursor`; when `KIOSK_HEADLESS_OK=1` and no `/sys/class/drm/card*-HDMI-A-*/status` reads `connected`, it runs `start.sh` directly with `KIOSK_HEADLESS=1`, which readalongbox's `start.sh` passes on as `READALONGBOX_HEADLESS`. Either way it runs without `exec`, so the log tail shows on tty1 when the app exits, and then the profile exits, so getty logs in again and the app restarts. Each `start.sh` caps the jack's `PCM` at -10 dB with `amixer -q -c Headphones sset PCM -- -10dB` (the `--` keeps `-10dB` from being read as options). Every script under the rootfs trees must be executable, since the build copies modes and startx and systemd execute them directly; a test checks this.

The tty1 single-owner invariant: `userconfig.service` is masked, and the install script checks the mask. The image is Pi OS Trixie Lite, which configures first boot with cloud-init; its default config would lock the `pi` user's password and set the hostname, so the install script disables cloud-init and the build removes its seed files. `pi` is the rescue user on tty2 and SSH, with its password from `pi_password` and its shell set to bash. A monitor plugged in after a headless boot is not picked up until the app restarts. If you touch tty1 ownership, plymouth, the cmdline, or `userconfig.service`/cloud-init, re-verify the invariant; getting it wrong looks like a black screen on boot.

### Images and releases (GitHub Actions)

`.github/workflows/image.yml` runs `make image` on pushes that touch `apps/`, `rootfs/`, `scripts/`, `tasks/`, `configs/`, the Makefile or the workflow, on `workflow_dispatch`, and on `v*` tags, which GitHub does not path-filter. It uploads both images as the `kiosk-rpi-arm64` artifact (7 days); a tag also stamps the version into both apps and publishes both images in one GitHub Release. The job is pinned to `ubuntu-24.04` because 26.04 dropped `qemu-user-static`, and it prunes the preinstalled toolcache first: the bake and two derives need the 5 GB base, one 5 GB derived copy at a time, and two compressed images.
