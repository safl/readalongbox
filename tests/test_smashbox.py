# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: BSD-3-Clause

"""Consistency checks on smashbox's data tables and bundled assets.

The Smashbox class needs a GPU renderer, so these tests stay at module
level, where a missing sample, an orphaned asset or a clip index that
points at the wrong builder would otherwise only show up on the kiosk.
"""

import os
import pathlib
import queue
import struct
import threading
import time
from pathlib import Path

import pygame
import pytest

import smashbox

SOUNDS = Path(smashbox.__file__).resolve().parent / "assets" / "sounds"
SAMPLE_EXTS = (".ogg", ".wav")


def _table_entries():
    for key_name, items in smashbox.Smashbox._KEY_CYCLES_TABLE.items():
        for category, base, clip in items:
            yield key_name, category, base, clip


@pytest.fixture(scope="module")
def mixer():
    os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
    pygame.mixer.init(frequency=smashbox.SAMPLE_RATE, size=-16, channels=2)
    yield
    pygame.mixer.quit()


def test_clip_indices_cover_builders():
    indices = [v for k, v in vars(smashbox).items() if k.startswith("CLIP_")]
    assert sorted(indices) == list(range(len(smashbox.CLIPART_BUILDERS)))


@pytest.mark.parametrize("builder", smashbox.CLIPART_BUILDERS,
                         ids=lambda b: b.__name__)
def test_clip_builders_draw_something(builder):
    surf = builder(64)
    assert surf.get_size() == (64, 64)
    assert surf.get_bounding_rect().width > 0



def test_theme_casts_name_clips_and_sounds(mixer):
    clips = range(len(smashbox.CLIPART_BUILDERS))
    assert set(smashbox.THEME_CAST) <= set(smashbox.THEME_ORDER)
    for cast in smashbox.THEME_CAST.values():
        assert cast["mascots"]
        for clip, sample in cast["mascots"]:
            assert clip in clips
            assert sample in smashbox._make_keyed_fallbacks()
        assert cast["home"] in clips
        assert set(cast["fanfare"]) <= set(clips)


@pytest.mark.parametrize("shape", sorted(
    {shape for t in smashbox.THEMES.values()
     for shape in (*t["shapes"], *smashbox.AMBIENT_SHAPES[t["ambient"]])}))
def test_every_theme_shape_draws_something(shape):
    surf = smashbox._make_shape_sprite(shape, (255, 0, 0), 18)
    assert surf.get_bounding_rect().width > 0


def test_key_cycle_keys_exist():
    for key_name, _, _, _ in _table_entries():
        assert hasattr(pygame, key_name), key_name


def test_every_cycled_sample_is_shipped():
    for _, category, base, _ in _table_entries():
        found = [SOUNDS / category / (base + ext) for ext in SAMPLE_EXTS
                 if (SOUNDS / category / (base + ext)).is_file()]
        assert found, f"{category}/{base} has no sample under {SOUNDS}"


def test_every_shipped_sample_is_cycled():
    used = {(category, base) for _, category, base, _ in _table_entries()}
    for category in ("animals", "instruments"):
        for path in (SOUNDS / category).iterdir():
            assert (category, path.stem) in used, f"{path} is never played"


def test_every_shipped_sample_is_attributed():
    attributions = (SOUNDS / "ATTRIBUTIONS.md").read_text(encoding="utf-8")
    for path in SOUNDS.rglob("*"):
        if path.suffix in SAMPLE_EXTS:
            rel = path.relative_to(SOUNDS).as_posix()
            assert rel in attributions, rel


def test_every_cycled_sample_has_synth_fallback(mixer):
    fallbacks = smashbox._make_keyed_fallbacks()
    for _, _, base, _ in _table_entries():
        assert isinstance(fallbacks.get(base), pygame.mixer.Sound), base


# Device names as SDL's ALSA backend reports them on a Pi 4. The jack
# entry is modelled on the card's ALSA description and has not been
# read off real hardware.
HDMI = "vc4-hdmi-0, MAI PCM i2s-hifi-0"
JACK = "bcm2835 Headphones, bcm2835 Headphones"
USB = "USB Audio Device, USB Audio"


@pytest.mark.parametrize("names, expected", [
    ([HDMI, JACK], JACK),
    ([USB, JACK], JACK),
    ([HDMI, USB], None),
    ([HDMI], None),
])
def test_pick_audio_device(monkeypatch, names, expected):
    monkeypatch.delenv("SMASHBOX_AUDIO_DEVICE", raising=False)
    monkeypatch.setattr(smashbox, "get_audio_device_names", lambda _capture: names)
    assert smashbox.Smashbox._pick_audio_device() == expected


def test_pick_audio_device_honours_override(monkeypatch):
    monkeypatch.setenv("SMASHBOX_AUDIO_DEVICE", USB)
    monkeypatch.setattr(smashbox, "get_audio_device_names", lambda _capture: [JACK])
    assert smashbox.Smashbox._pick_audio_device() == USB


def test_papirus_hat_present(tmp_path):
    assert not smashbox.papirus_hat_present(tmp_path)
    (tmp_path / "product").write_bytes(b"PaPiRus ePaper HAT v1.91\0")
    assert smashbox.papirus_hat_present(tmp_path)
    (tmp_path / "product").write_bytes(b"Inky Impression\0")
    assert not smashbox.papirus_hat_present(tmp_path)


def test_papirus_buttons():
    pins = [pin for pin, _x in smashbox.PAPIRUS_BUTTONS.values()]
    assert len(pins) == len(set(pins)) == 4
    by_x = sorted(smashbox.PAPIRUS_BUTTONS, key=lambda n: smashbox.PAPIRUS_BUTTONS[n][1])
    assert by_x == ["game", "theme", "vol-", "vol+"]
    # Pressing the leftmost button must do what the leftmost label says.
    assert [smashbox.PAPIRUS_BUTTONS[n][0] for n in by_x] == [21, 20, 26, 16]
    # Pressing the leftmost button must do what the leftmost label says.
    assert [smashbox.PAPIRUS_BUTTONS[n][0] for n in by_x] == [21, 20, 26, 16]
    assert smashbox.PAPIRUS_LABELS.keys() == smashbox.PAPIRUS_BUTTONS.keys()
    assert set(smashbox.PAPIRUS_TITLES) == set(smashbox.Smashbox.GAME_STATES)


def test_step_volume_stays_below_the_cap():
    top = smashbox.VOLUME_MAX_DB
    assert smashbox.step_volume(top, 1) == top
    assert smashbox.step_volume(top, -1) == top - smashbox.VOLUME_STEP_DB
    assert smashbox.step_volume(smashbox.VOLUME_MIN_DB, -1) == smashbox.VOLUME_MIN_DB
    assert (top - smashbox.VOLUME_MIN_DB) % smashbox.VOLUME_STEP_DB == 0


def test_start_sh_sets_the_volume_cap():
    start = (Path(smashbox.__file__).parent / "rootfs/opt/smashbox/start.sh").read_text()
    # Without the --, amixer reads a negative level as options.
    assert f"sset PCM -- {smashbox.VOLUME_MAX_DB}dB" in start


def test_set_jack_volume(monkeypatch):
    calls = []
    monkeypatch.setattr(smashbox.subprocess, "run", lambda cmd, **kw: calls.append(cmd))
    smashbox.set_jack_volume(-19)
    assert calls == [["amixer", "-q", "-c", "Headphones", "sset", "PCM", "--", "-19dB"]]

    def missing(cmd, **kw):
        raise FileNotFoundError("amixer")

    monkeypatch.setattr(smashbox.subprocess, "run", missing)
    smashbox.set_jack_volume(-19)  # reported, not raised


def test_framebuffer_bytes_inverts_and_pads():
    surf = pygame.Surface((3, 2))
    surf.fill((255, 255, 255))
    data = smashbox.framebuffer_bytes(surf, 16)
    assert len(data) == 16 * 2
    assert data[:12] == bytes(12)  # white is written as XRGB black
    surf.fill((0, 0, 0))
    assert smashbox.framebuffer_bytes(surf, 12)[:3] == b"\xff\xff\xff"


@pytest.fixture
def fonts():
    pygame.font.init()
    yield
    pygame.font.quit()


def test_papirus_frame_shows_the_volume(fonts):
    size = (264, 176)

    def dark(volume_db):
        frame = smashbox.papirus_frame("counting", "space", volume_db, "10.0.0.2", size)
        assert frame.get_size() == size
        return sum(frame.get_at((x, y))[0] == 0 for x in range(size[0]) for y in range(size[1]))

    loudest, quietest = dark(smashbox.VOLUME_MAX_DB), dark(smashbox.VOLUME_MIN_DB)
    assert loudest > quietest  # the bar fills with the volume


@pytest.fixture
def mock_pins():
    gpiozero = pytest.importorskip("gpiozero")
    from gpiozero.pins.mock import MockFactory
    gpiozero.Device.pin_factory = MockFactory()
    yield gpiozero
    gpiozero.Device.pin_factory.reset()
    gpiozero.Device.pin_factory = None


@pytest.fixture
def papirus(tmp_path, monkeypatch, mock_pins, fonts):
    """A PapirusPanel on mock pins, with a fake sysfs and a regular file as
    the framebuffer device."""
    graphics, dev = tmp_path / "graphics", tmp_path / "dev"
    dev.mkdir()
    fb = graphics / "fb1"
    fb.mkdir(parents=True)
    (fb / "name").write_text("repaperdrmfb\n")
    (fb / "stride").write_text("1056\n")
    (fb / "virtual_size").write_text("264,176\n")
    (dev / "fb1").write_bytes(b"")
    presses = queue.Queue()
    flushes = []
    monkeypatch.setattr(smashbox, "framebuffer_flush",
                        lambda f: flushes.append(pathlib.Path(f.name).stat().st_size))
    panel = smashbox.PapirusPanel(presses, graphics, dev)
    panel.flushes = flushes
    for pin, _x in smashbox.PAPIRUS_BUTTONS.values():
        mock_pins.Device.pin_factory.pin(pin).drive_high()  # the HAT's pull-ups
    panel.presses_seen = presses
    panel.fb_file = dev / "fb1"
    yield panel
    panel.close()


def test_papirus_panel_queues_presses_and_draws_changes(papirus, mock_pins):
    assert papirus.status == "264x176, ok"
    pin = mock_pins.Device.pin_factory.pin(smashbox.PAPIRUS_BUTTONS["vol-"][0])
    pin.drive_low()
    time.sleep(0.1)
    pin.drive_high()
    time.sleep(0.1)
    assert papirus.presses_seen.get_nowait() == "vol-"
    assert papirus.presses_seen.empty()
    papirus.show("smash", "space", -10)
    assert papirus.wait_idle()
    assert papirus.fb_file.stat().st_size == 1056 * 176
    papirus.fb_file.write_bytes(b"")
    papirus.show("smash", "space", -10)
    assert papirus.wait_idle()
    assert papirus.fb_file.stat().st_size == 0  # unchanged, not redrawn
    papirus.show("smash", "space", -13)
    assert papirus.wait_idle()
    assert papirus.fb_file.stat().st_size == 1056 * 176


def test_papirus_panel_finds_a_late_display(papirus, tmp_path):
    (tmp_path / "graphics" / "fb1" / "name").write_text("vc4drmfb\n")
    panel = smashbox.PapirusPanel(queue.Queue(), tmp_path / "graphics", tmp_path / "dev")
    try:
        assert panel.status.startswith("no display")
        (tmp_path / "graphics" / "fb1" / "name").write_text("repaperdrmfb\n")
        panel.show("smash", "space", -10)  # within RETRY_SECONDS: no attempt
        assert panel.fb is None
        panel._tried_at -= smashbox.PapirusPanel.RETRY_SECONDS
        panel.show("smash", "space", -10)
        assert panel.fb == tmp_path / "dev" / "fb1"
    finally:
        panel.close()


def test_papirus_panel_flushes_each_frame_it_writes(papirus):
    # The repaper driver draws on a mode set, not on write().
    papirus.show('smash', 'space', -10)
    assert papirus.wait_idle()
    assert papirus.flushes == [1056 * 176]


def test_papirus_panel_refreshes_without_holding_up_the_game(papirus, monkeypatch):
    # The driver's refresh takes 1.4 to 1.9 s on a Pi 4.
    release = threading.Event()
    flushed = []

    def slow_flush(f):
        flushed.append(time.monotonic())
        release.wait(5.0)

    monkeypatch.setattr(smashbox, "framebuffer_flush", slow_flush)
    t0 = time.monotonic()
    for volume_db in (-10, -13, -16, -19):
        papirus.show("smash", "space", volume_db)
    assert time.monotonic() - t0 < 1.0
    assert not papirus.wait_idle(0.2)
    release.set()
    assert papirus.wait_idle()
    # The first frame, then only the newest of those that waited.
    assert len(flushed) == 2


def test_framebuffer_flush_forces_a_mode_set(monkeypatch, tmp_path):
    calls = []

    def ioctl(f, request, arg):
        if request == smashbox.FBIOGET_VSCREENINFO:
            struct.pack_into("I", arg, 0, 264)
            struct.pack_into("I", arg, smashbox.FB_VAR_ACTIVATE, 0x4)
        calls.append((request, bytes(arg)))

    monkeypatch.setattr(smashbox.fcntl, "ioctl", ioctl)
    with open(tmp_path / "fb", "wb") as f:
        smashbox.framebuffer_flush(f)
    assert [request for request, _arg in calls] == [smashbox.FBIOGET_VSCREENINFO,
                                                     smashbox.FBIOPUT_VSCREENINFO]
    put = calls[1][1]
    assert struct.unpack_from("I", put, 0)[0] == 264
    activate = struct.unpack_from("I", put, smashbox.FB_VAR_ACTIVATE)[0]
    assert activate == 0x4 | smashbox.FB_ACTIVATE_FORCE
