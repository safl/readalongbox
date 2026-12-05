<!--
SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>

SPDX-License-Identifier: BSD-3-Clause
-->

# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A fullscreen pygame "keyboard smash" toy for toddlers, plus a [cijoe](https://github.com/safl/cijoe) pipeline that bakes it into a flashable Raspberry Pi OS image that boots straight into the app. Two artifacts, one repo:

- `smashbox.py` — the pygame app (single file, ~3000 lines).
- `tasks/` + `configs/` + `scripts/` + `rootfs/` — cijoe workflow that turns upstream RPi OS Lite arm64 into a kiosk image.

The hardware is a Pi 4, a small HDMI monitor, a USB keyboard and a USB-powered speaker, built into a wooden backgammon case and run from a 10000 mAh USB power bank, with every part left in view. It is carried around like a laptop, not plugged into a TV.

## Commands

```
make venv             # create .venv with pygame, numpy, gpiozero, ruff, pytest (PY=python3.13 if the host python has no pygame wheel)
make run              # windowed (SMASHBOX_WINDOWED=1) — preferred under WSLg
make run-fullscreen   # fullscreen
make lint             # ruff (config in pyproject.toml)
make test             # pytest under SDL dummy drivers
make media-deps       # pipx install cijoe (one-time)
make image            # build via cijoe → ~/system_imaging/disk/smashbox-rpi-arm64.img.gz
make clean / clean-image / distclean
```

`make image` is `cijoe tasks/build.yaml --monitor -c configs/rpi.toml`. The variant is parametric (`VARIANT=rpi` by default) so a second target could be added later by dropping a new `configs/<name>.toml`.

`tests/test_smashbox.py` covers module-level data, clip-art indices and `_KEY_CYCLES_TABLE` against the files in `assets/sounds/` (every sample is bound, shipped, attributed, and has a synth fallback), and the PaPiRus panel. `tests/test_games.py` constructs `Smashbox()` on SDL's `offscreen` driver and software renderer and plays the game modes through `handle_event`. `tests/test_build_script.py` covers the image script and `rootfs/`. The smash mode's input handling and the drawing are exercised by running the app. `.github/workflows/ci.yml` runs `make lint test` on pushes and PRs.

Runtime env vars the app honors: `SMASHBOX_WINDOWED`, `SMASHBOX_LOGICAL_HEIGHT` (defaults to 1080 — caps render res and GPU-scales above that), `SMASHBOX_AUDIO_DEVICE` (force a device name), `SMASHBOX_AUDIO_BUFFER` (default 256 samples), `SMASHBOX_SOUNDS_DIR` (sample root override). When no `DISPLAY`/`WAYLAND_DISPLAY` is present the app sets `SDL_VIDEODRIVER=kmsdrm`. On a Pi (detected via `/proc/device-tree/model`) it also sets `SDL_AUDIODRIVER=alsa` so SDL skips the pulse/pipewire probes.

Image build knobs (in `configs/rpi.toml`): `[smashbox] pi_password`, `[smashbox] wifi_country`, `[system-imaging.images.smashbox-rpi-arm64]` block (URL, paths, target size, gzip level).

## App architecture (`smashbox.py`)

Single file, one class `Smashbox` that owns everything. Section banners (`# Themes`, `# Clip-art`, `# Audio`, `# Particles and floating letters`, `# Main app`) carve it into:

- **Themes** (`THEMES`, `THEME_ORDER`) — pure data: bg gradient, palette, sprite shape, ambient style.
- **Clip-art** (`_clip_*`, registered in `CLIPART_BUILDERS` with matching `CLIP_*` indices) — sprites drawn from pygame primitives at any size. Intentional: no asset files, scales to 4K, no font/emoji dependency.
- **Sound synth** (`_make_piano`, `_make_swoosh`, `_make_bird`, ...) — every fallback sound is generated from numpy arrays at startup via `_to_sound` (1.5 ms fade-in, 10 ms fade-out to mask truncated synth tails). Recorded samples in `assets/sounds/{animals,instruments,counts}/<basename>.{ogg,wav}` override the synth fallbacks at load time (see `_load_samples_by_basename`); the fallbacks live in `_make_keyed_fallbacks`. `counts/` holds optional spoken Danish digits and is not in the repo. Every recorded sample needs an entry in `assets/sounds/ATTRIBUTIONS.md`.
- **Key cycles** (`_KEY_CYCLES_TABLE`) — animal/instrument keys are bound by their **Danish first letter** (F → fugl/fløjte/frø/får, G → guitar/gris, K → kat/ko/klaver, X → two xylofon samples, etc.). Keys with multiple items round-robin through them on each press. `_play_for_keydown` advances the per-key counter and returns the matching `clip_idx` so `burst` shows the paired sprite.
- **Rendering primitives** — `Particle`, `FloatingSprite`.
- **`Smashbox`** (~1500 lines) — init, main loop, input, the game modes.

Four game modes cycled via the supervisor panel's `g` key (or the PaPiRus HAT's game button), tracked in `self.game_state`:

```
GAME_STATES = ("smash", "counting", "counting-30", "whack-a-mole")
```

In the game modes, only the correct next key is reactive — wrong keys / mouse / touch trigger a gentle shake + soft two-tone "nope" (`_trigger_nope`, debounced 0.30 s). `whack-a-mole` picks a random A-Z or 0-9 target each round; `counting` walks the Danish 1..9 sequence (no zero in the count) and shows a bottom-row 1..9 strip that fills gray→green as each digit is hit (`_draw_count_row`). On hitting 9 the row reads all-green and a bigger fanfare (`_trigger_count_fanfare`: ring of 8 bursts around centre + 24 scattered bursts + opening chime/boom/pop chord + diatonic up-and-down piano run, spread across `COUNT_FANFARE_SECS` ≈ 4 s) plays. After the fanfare the target becomes **"0"** — the dedicated reset key — and the toddler has to press 0 to start a new row. `_count_pos` past the end is the "row complete, awaiting 0" sentinel; there's no auto-reset. 0 is not part of the count sequence, so pressing it during the count gets the same nope as any other wrong key. `counting-30` is the same game up to 30: `COUNT_TO` holds each counting game's end, a two-digit number is typed digit by digit (`count_press`, with the typed prefix in `_number_typed` and drawn green in the target), a wrong digit starts the number over, and a repeated first digit starts it again with that digit, so a double-tapped 1 on the way to 10 still counts, and the strip is three rows of ten (`count_row_layout`). `tests/test_games.py` plays both counting games through `Smashbox` on SDL's `offscreen` driver with `SDL_RENDER_DRIVER=software`, so they need no GL (the CI runner has none). Post-hit target picking is **eager** in `_handle_game_keypress` (not lazy in `_tick_target`) — toddler mashes used to advance 1→4 because the OLD target stayed matchable in the ~16 ms gap between `_target_next_at` expiring and the next frame; eager pick closes that race. Mode-specific branching lives inline in the update/draw/input methods (search `self.game_state` and `COUNT_TO`) rather than in subclasses.

### PaPiRus e-ink HAT

`PapirusPanel` drives a Pi Supply PaPiRus ePaper HAT (2.7" panel): its four buttons (`PAPIRUS_BUTTONS`: next game, next theme, volume down, volume up) are queued on `papirus_presses`, which `handle_papirus` reads every frame, calling `toggle_game_mode`, `cycle_theme` or `set_jack_volume`. The volume is the jack's `PCM` level, set with `amixer` in `VOLUME_STEP_DB` steps between `VOLUME_MIN_DB` and `VOLUME_MAX_DB`, the -10 dB cap that `start.sh` sets at every start. The e-ink panel shows the game, the theme, a volume bar and the IP address (`ip_address`, refreshed every `IP_SECONDS`), drawn with pygame into the repaper driver's framebuffer, inverted because the driver shows XRGB white as black on this panel, and redrawn only on change. The HAT pulls its button lines up and a press pulls them low; on the test board presses registered with the Pi's pull-down and not with its pull-up, so the buttons are `DigitalInputDevice`s with `pull_up=False` and a press is a deactivation. `Smashbox` creates the panel only when `/proc/device-tree/hat/product` names the HAT. The tests cover it with gpiozero's `MockFactory` and a fake sysfs.

### GPU pipeline

Uses `pygame._sdl2.video.Window` / `Renderer` / `Texture` rather than the classic `pygame.display.set_mode` surface. Surfaces are uploaded as Textures and drawn on the GPU. `renderer.logical_size` sets an internal render resolution which the GPU scales to the physical panel — this is how 4K is handled cheaply (cap logical height at 1080 by default). All hot-path `Texture.draw(dstrect=...)` and renderer `fill_rect/draw_rect` calls pass plain 4-tuples, not `pygame.Rect` instances, to avoid per-frame allocations.

### Audio

`pygame.mixer.pre_init` runs **before** `pygame.init()` (mandatory ordering). The app then enumerates devices with `pygame._sdl2.audio.get_audio_device_names`, picks the Pi's 3.5 mm jack (`JACK_HINTS` substring match), and `mixer.quit()` + `mixer.init(devicename=...)` to bind to it. Falls back to default device if the named device fails to open or this pygame build doesn't accept `devicename`. After init, the actual mixer sample rate is queried back via `pygame.mixer.get_init()` and the module-level `SAMPLE_RATE` is mutated to match — synth functions read it lazily, so the sound bank is built at whatever rate the device accepted (the jack takes the requested 44.1 kHz). 16 mixer channels, 256-sample buffer.

### Supervisor gate

Exit is gated behind either holding the top-left `CORNER_SIZE` corner for `CORNER_HOLD_SECONDS`, or typing `SUPERVISOR_WORD` ("iddqd"). Inside the panel: `t` theme, `m` mute, `f` fullscreen, `g` mode, `r` reset, `q` quit, `Esc` resume. **Do not** add `TEXTINPUT` / `TEXTEDITING` to the `pygame.event.set_blocked` list — on Bookworm's pygame 2.1.x, that has been observed to leave `KEYDOWN.unicode` empty and silently break the iddqd backdoor. The image now has Trixie's pygame 2.6.1, where it has not been tried.

## Image build pipeline

Linux-only build host. Needs: `qemu-user-static binfmt-support sudo parted losetup gzip xz-utils curl openssl e2fsprogs`, plus `cijoe` via `make media-deps`. On Ubuntu 26.04 and later `qemu-user-static` is gone; install `qemu-user-binfmt`, whose `qemu-aarch64` is static and accepted by the script. Without systemd (WSL) its binfmt entry is not registered automatically. Run as a normal user; the cijoe script `sudo`s for the loop-mount + chroot parts.

Layout:

- `configs/rpi.toml` — TOML config: image URL, paths, `pi_password`, `wifi_country`, gzip level.
- `tasks/build.yaml` — single-step cijoe workflow that calls `rpi_image_customize`.
- `scripts/rpi_image_customize.py` — the script that does the work. Mirrors `add_args(parser)` / `main(args, cijoe)` convention from the sibling `bty` / `tellybox` repos.
- `rootfs/` — overlay tree bulk-copied (`cp -a`) over the mounted Pi rootfs. Ownership for `/home/smashbox` is fixed inside the chroot once the user exists.
- Output: `~/system_imaging/disk/smashbox-rpi-arm64.img{,.gz,.gz.sha256}`.

Pipeline steps (all in `rpi_image_customize.py`):

1. Download (cached at `~/system_imaging/cloud/`) and `xz -d` the pinned RPi OS Lite arm64 image (Trixie).
2. `truncate` to `target_size_gib`, `losetup --partscan`, `parted resizepart 2 100%`, `e2fsck -fy`, `resize2fs`.
3. Mount root + `boot/firmware`; bind-mount `/proc /sys /dev /dev/pts`.
4. `cp -a rootfs/.` over the mounted root; `install` `smashbox.py` from the repo root into `/opt/smashbox/`.
5. Boot-partition: comment out the stock `dtoverlay=vc4-kms-v3d` line, append the HDMI/audio fragment to `config.txt` with begin/end markers (idempotent), and fail unless exactly one `vc4-kms-v3d` overlay remains; append quiet/plymouth flags to `cmdline.txt`; `touch ssh`; delete the cloud-init seed files (`CLOUD_INIT_SEEDS`).
6. Host-side `openssl passwd -6` to hash `pi_password` → handed to chroot via `/tmp/pi-creds`.
7. Drop `qemu-aarch64-static` into the chroot. `chroot` and run the install script: `apt-get install` X + pygame stack + NetworkManager + plymouth, create `smashbox` + `pi` users, enable services, slim caches/docs/logs.
8. Restore the original resolv.conf, remove qemu-static, zero free space (helps gzip), unmount everything, detach loop, `gzip -9`, write sha256 manifest.

### Kiosk boot story (load-bearing — don't break)

- `tty1`: `getty@tty1` autologin drop-in (`rootfs/etc/systemd/system/getty@tty1.service.d/autologin.conf`) logs in user `smashbox`. Their `.bash_profile` (only on `tty1` with no `$DISPLAY`) runs `startx /opt/smashbox/start.sh -- vt1 -nocursor`. **Single owner of tty1.** The chroot install masks `userconfig.service`. The image is Pi OS Trixie Lite, which configures first boot with cloud-init; its default config would lock the `pi` user's password and set the hostname, so the install script disables cloud-init and the build removes its seed files from the boot partition.
- `tty2`: stock `getty@tty2`. `Ctrl+Alt+F2` → log in as `pi` (NOPASSWD sudo) for rescue.
- `sshd` enabled out of the box; `pi` user password baked in from `[smashbox] pi_password`. We **do not** use `/boot/firmware/userconf.txt` because that triggers `userconfig.service`, which would also fight for tty1. The stock image already has a `pi` user with a `nologin` shell, left for `userconfig.service` to fix, so the install script sets its shell to bash and removes `/etc/ssh/sshd_config.d/rename_user.conf`.
- `.bash_profile` runs `startx` rather than `exec startx` so when the app exits it can `tail` `~/smashbox.log` and `Xorg.0.log` errors to tty1 before getty respawns — debuggability without ssh.
- `smashbox-wifi-unblock.service` runs `iw reg set $COUNTRY` + `rfkill unblock all` at boot. Without this, the radio is soft-blocked on first boot and wifi is invisible in `nmtui`.
- Audio goes out the 3.5 mm jack to a powered speaker, because USB audio was flaky and HDMI audio never worked with the kiosk's monitor. The stock `config.txt` enables the jack (`dtparam=audio=on`); `rootfs/boot/firmware/smashbox.txt` drops HDMI audio (`vc4-kms-v3d,noaudio`), and the build comments out the stock `vc4-kms-v3d` line so the overlay loads once. Never put a `dtparam=` below that overlay line in the fragment: it becomes an overlay parameter, and the overlay's `audio` parameter turns HDMI audio back on. `start.sh` pins the jack's `PCM` control to -10 dB before launching: a fresh image would settle at -20 dB, and anything near 0 dB lets a toddler on the speaker's knob make it very loud. `rootfs/etc/modprobe.d/smashbox-no-usb-audio.conf` blocks `snd_usb_audio`, so the speaker, which takes its power over USB, never registers as a sound card.
- `smashbox-papirus.service` runs `rootfs/usr/local/sbin/smashbox-papirus`, which loads the `papirus` overlay (`panel=e2271cs021`) only when the HAT's EEPROM names a PaPiRus, and removes it at shutdown. It runs after plymouth quits and is ordered against the shutdown splashes, because plymouthd draws on the e-ink DRM device too (on readalongbox, a shutdown with the overlay loaded left a plymouthd backtrace on the panel). X and the app do not wait for it. `rootfs/etc/udev/rules.d/70-smashbox-papirus.rules` gives `video` the framebuffer, and `rootfs/etc/X11/xorg.conf.d/10-smashbox-no-gpu-screens.conf` sets `AutoAddGPU` off so X does not add the e-ink panel as a GPU screen; that has not been tried with a monitor attached.
- `smashbox-cpu-perf.service` pins `cpufreq/scaling_governor` to `performance` so the ondemand-governor ramp-up doesn't show as a one-frame-late letter on a toddler's first press.

If you touch tty1 ownership, plymouth, the cmdline, or `userconfig.service`/cloud-init, re-verify the single-owner-of-tty1 invariant — getting it wrong looks like a black screen on boot.

### Images and releases (GitHub Actions)

`.github/workflows/image.yml` runs the same `make image` pipeline. Its `build` job uploads `.img.gz` + `.sha256` as a workflow artifact (7-day retention) for flashing and testing; `gh run download <run-id>` fetches it. Triggers:

- **Branch push** touching something that ends up in the image (`smashbox.py`, `assets/`, `rootfs/`, `scripts/`, `tasks/`, `configs/`, `Makefile`, the workflow itself). Docs and tests alone do not build. A newer push to the same branch cancels a running build.
- **`workflow_dispatch`** (`gh workflow run image.yml --ref <branch>`) — builds on demand.
- **Tag push** (`git push origin v1.2.3`) — always builds, since GitHub does not apply path filters to tags, stamps the tag into `__version__`, and then the `release` job publishes the artifact as a GitHub Release. Only that job has `contents: write`.

The runner needs to free ~6 GB before the build: ~700 MB compressed image + 5 GB raw + downloaded RPi OS Lite source. The workflow prunes preinstalled toolcache (dotnet, android, ghc, codeql) up front. The job is pinned to `ubuntu-24.04` because 26.04 dropped `qemu-user-static`; it and `binfmt-support` are installed inline; the chroot step then runs aarch64 binaries on the x86_64 runner.
