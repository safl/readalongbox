# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: BSD-3-Clause

"""Readalongbox: a fullscreen player for read-along books digitized from tape.

A book is one recorded tape side plus the times of its page-turn chimes,
optionally with scans of the pages. The shelf shows the covers; choosing a
book, or placing its RFID tag on the reader, plays the recording. With
scans, the page on screen turns at each chime. Without them, the cover is
shown with a page counter that advances at each chime, for reading along
in the printed book. An audiobook has chapters in place of pages, or none:
it shows its cover, and opens where it was left, see Bookmarks. Books are
read from a USB stick, see books_roots().

Without a display (READALONGBOX_HEADLESS=1), a book's tag starts it, the same
tag again pauses and resumes it, and an unknown tag plays a short two-tone
sound. A Stream Deck Mini, see DECK_KEYS, a PaPiRus e-ink HAT, see
PAPIRUS_BUTTONS, or arcade buttons on GPIO, see BUTTONS, play/pause, turn
pages and stop; their icons or lamps light when pressing them does
something. The Stream Deck and the PaPiRus also show the cover and page.

Supervisor gate to exit:
    * hold the top-left corner for ~2 seconds, OR
    * type the cheat code "iddqd".
Inside the supervisor panel:
    [r] rescan books, [m] mute/unmute, [f] toggle fullscreen,
    [q] quit, [esc] resume.
"""

from __future__ import annotations

# Bumped manually before tagging a release. The image workflow replaces
# this line with the pushed tag, so tagged images report the tag.
__version__ = "0.3.2"

import sys

# Answered before the SDL imports so it works without pygame installed.
if any(a in ("--version", "-V") for a in sys.argv[1:]):
    print(f"readalongbox {__version__}")
    sys.exit(0)

import array
import fcntl
import bisect
import functools
import json
import math
import os
import queue
import re
import threading
import struct
import time
import tomllib
import zlib
from dataclasses import dataclass
from pathlib import Path

# Prefer the KMS/DRM video driver when no display server is present.
if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
    os.environ.setdefault("SDL_VIDEODRIVER", "kmsdrm")
os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
# SDL turns SIGTERM into a QUIT event, which the main loop ignores so a
# child cannot close the app. Without SDL's handlers, systemd's SIGTERM at
# shutdown ends the process instead of waiting out the stop timeout.
os.environ.setdefault("SDL_NO_SIGNAL_HANDLERS", "1")

# Pi OS Lite has no Pulse/Pipewire; going straight to ALSA skips SDL's
# failing probes of those, which cost time at init and can end on the
# dummy driver.
try:
    with open("/proc/device-tree/model", "rb") as _f:
        if b"Raspberry Pi" in _f.read():
            os.environ.setdefault("SDL_AUDIODRIVER", "alsa")
except OSError:
    pass

import pygame  # noqa: E402
from pygame._sdl2.video import Renderer, Texture, Window  # noqa: E402

try:
    from pygame._sdl2.audio import get_audio_device_names  # noqa: E402
except ImportError:
    get_audio_device_names = None  # type: ignore[assignment]

try:
    from smartcard.System import readers as pcsc_readers  # noqa: E402
except ImportError:
    pcsc_readers = None  # type: ignore[assignment]

try:
    import gpiozero  # noqa: E402
except ImportError:
    gpiozero = None  # type: ignore[assignment]

try:
    from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps  # noqa: E402
except ImportError:
    Image = None  # type: ignore[assignment]

try:
    from StreamDeck.DeviceManager import DeviceManager  # noqa: E402
    from StreamDeck.ImageHelpers import PILHelper  # noqa: E402
except ImportError:
    DeviceManager = None  # type: ignore[assignment,misc]


# ---------------------------------------------------------------------------
# Library
# ---------------------------------------------------------------------------

BOOK_FILE = "book.toml"
# Formats pygame.mixer.music can start at an offset. Bookworm's SDL_mixer
# could not for WAV; Trixie's has not been tried, and the importer writes Ogg.
AUDIO_EXTS = (".ogg", ".mp3")
IMAGE_EXTS = (".jpg", ".jpeg", ".png")
# The USB stick is mounted here by the image, see rootfs/etc/udev/rules.d/.
USB_BOOKS_DIR = Path("/media/readalong/books")
# An audiobook opens this far before where it was left, so the listener
# hears the sentence that was cut off.
RESUME_REWIND_SECS = 5.0
# While an audiobook plays, its position is written this often, since the
# box is usually stopped by pulling the plug.
BOOKMARK_SECS = 30.0
# The left and right keys skip this far in an audiobook without chapters.
SKIP_SECS = 30.0


class BookError(Exception):
    pass


@dataclass(frozen=True)
class Book:
    path: Path
    title: str
    audio: Path
    turns: tuple[float, ...]
    cover: Path | None
    pages: tuple[Path, ...]
    tags: tuple[str, ...]
    duration: float | None = None
    # For an audiobook, ``turns`` holds where its chapters start, and each
    # chapter counts as a page.
    audiobook: bool = False

    @property
    def page_count(self) -> int:
        return len(self.turns) + 1


_HEX_RE = re.compile(r"^[0-9A-F]+$")


def normalize_tag(text: str) -> str:
    """Return a tag UID as uppercase hex without separators, so that
    "04:a1:b2" and "04 A1 B2" name the same tag."""
    uid = re.sub(r"[\s:\-]", "", str(text)).upper()
    if not uid or len(uid) % 2 or not _HEX_RE.match(uid):
        raise BookError(f"tag {text!r} is not a hex UID")
    return uid


def _book_file(directory: Path, name, key: str, exts: tuple[str, ...]) -> Path:
    if not isinstance(name, str) or not name:
        raise BookError(f"{key} must be a file name")
    path = directory / name
    if path.suffix.lower() not in exts:
        raise BookError(f"{key} {name!r} is not one of {', '.join(exts)}")
    if not path.is_file():
        raise BookError(f"{key} {name!r} does not exist")
    return path


def load_book(directory: Path) -> Book:
    """Parse and check ``<directory>/book.toml``. Raises BookError naming
    the first problem, so a broken book is reported rather than played."""
    directory = Path(directory)
    try:
        with open(directory / BOOK_FILE, "rb") as fh:
            data = tomllib.load(fh)
    except OSError as e:
        raise BookError(f"cannot read {BOOK_FILE}: {e.strerror}") from e
    except tomllib.TOMLDecodeError as e:
        raise BookError(f"{BOOK_FILE}: {e}") from e
    except UnicodeDecodeError as e:
        raise BookError(f"{BOOK_FILE} is not UTF-8 text") from e

    title = data.get("title", directory.name)
    if not isinstance(title, str) or not title.strip():
        raise BookError("title must be a non-empty string")
    if "audio" not in data:
        raise BookError("audio is missing")
    audio = _book_file(directory, data["audio"], "audio", AUDIO_EXTS)

    if "turns" in data and "chapters" in data:
        raise BookError("a book has turns or chapters, not both")
    # A book without turns is an audiobook, with or without chapters.
    audiobook = "turns" not in data
    key = "chapters" if audiobook else "turns"
    turns = data.get(key, [])
    if not isinstance(turns, list) or not all(
            isinstance(t, (int, float)) and not isinstance(t, bool) for t in turns):
        raise BookError(f"{key} must be a list of seconds")
    turns = tuple(float(t) for t in turns)
    if not all(math.isfinite(t) for t in turns):
        raise BookError(f"{key} must be finite")
    if any(t <= 0 for t in turns) or any(b <= a for a, b in zip(turns, turns[1:], strict=False)):
        raise BookError(f"{key} must be positive and increasing")

    cover = None
    if "cover" in data:
        cover = _book_file(directory, data["cover"], "cover", IMAGE_EXTS)

    pages = data.get("pages", [])
    if audiobook and pages:
        raise BookError("pages need turns")
    if not isinstance(pages, list):
        raise BookError("pages must be a list of file names")
    pages = tuple(_book_file(directory, p, "pages", IMAGE_EXTS) for p in pages)
    if pages and len(pages) != len(turns) + 1:
        raise BookError(f"{len(pages)} pages need {len(pages) - 1} turns, "
                        f"found {len(turns)}")
    if cover is None and pages:
        cover = pages[0]

    tags = data.get("tags", [])
    if not isinstance(tags, list):
        raise BookError("tags must be a list of UIDs")
    tags = tuple(normalize_tag(t) for t in tags)

    duration = data.get("duration")
    if duration is not None:
        if (not isinstance(duration, (int, float)) or isinstance(duration, bool)
                or not math.isfinite(duration) or duration <= 0):
            raise BookError("duration must be a positive number of seconds")
        duration = float(duration)

    return Book(directory, title.strip(), audio, turns, cover, pages, tags, duration, audiobook)


def books_roots() -> list[Path]:
    """Directories holding one sub-directory per book.

    ``READALONGBOX_BOOKS_DIR`` (``os.pathsep``-separated) when set, else the
    USB stick and ``books/`` next to this script, for development. The
    repository's ``books/`` is ignored by git; the recordings are not
    ours to distribute."""
    override = os.environ.get("READALONGBOX_BOOKS_DIR")
    if override:
        return [Path(p) for p in override.split(os.pathsep) if p]
    return [USB_BOOKS_DIR, Path(__file__).resolve().parent / "books"]


def load_library(roots: list[Path]) -> tuple[list[Book], list[str]]:
    """Return the loadable books sorted by title, and one message per book
    that failed to load or whose tag another book already claims."""
    books, errors = [], []
    for root in roots:
        try:
            dirs = sorted(p for p in Path(root).iterdir() if (p / BOOK_FILE).is_file())
        except OSError:
            continue
        for d in dirs:
            try:
                books.append(load_book(d))
            except BookError as e:
                errors.append(f"{d.name}: {e}")
            except OSError as e:  # the stick was pulled, or is failing
                errors.append(f"{d.name}: {e.strerror or e}")
    books.sort(key=lambda b: (b.title.casefold(), str(b.path)))
    owner: dict[str, Book] = {}
    for b in books:
        for tag in b.tags:
            if tag in owner:
                errors.append(f"{b.path.name}: tag {tag} is also on "
                              f"{owner[tag].path.name}")
            else:
                owner[tag] = b
    return books, errors


def state_dir() -> Path:
    """Where the app keeps what it must remember across restarts:
    ``READALONGBOX_STATE_DIR`` when set, else the XDG state directory."""
    override = os.environ.get("READALONGBOX_STATE_DIR")
    if override:
        return Path(override)
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(base) / "readalongbox"


class Bookmarks:
    """The position in seconds where each audiobook was left, by the name
    of its directory, so a book keeps its place when the stick is mounted
    elsewhere. The file is replaced whole on every change, so a power cut
    leaves the old or the new file and never half of one."""

    FILE = "bookmarks.json"

    def __init__(self, directory: Path):
        self.path = Path(directory) / self.FILE
        self.positions: dict[str, float] = {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.positions = {k: float(v) for k, v in data.items()
                              if isinstance(v, (int, float)) and math.isfinite(v)}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, AttributeError) as e:
            print(f"[bookmarks] {self.path}: {e}; starting without", flush=True)

    def get(self, book: Book) -> float:
        return self.positions.get(book.path.name, 0.0)

    def set(self, book: Book, seconds: float):
        seconds = round(max(0.0, seconds), 1)
        if self.positions.get(book.path.name) != seconds:
            self.positions[book.path.name] = seconds
            self._write()

    def clear(self, book: Book):
        if self.positions.pop(book.path.name, None) is not None:
            self._write()

    def _write(self):
        tmp = self.path.with_suffix(".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.positions, fh, indent=1, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except OSError as e:
            print(f"[bookmarks] {self.path}: {e}", flush=True)


def book_for_tag(books: list[Book], uid: str) -> Book | None:
    for b in books:
        if uid in b.tags:
            return b
    return None


def page_at(turns: tuple[float, ...], t: float) -> int:
    """Index of the page showing at ``t`` seconds into the recording."""
    return bisect.bisect_right(turns, t)


def page_start(turns: tuple[float, ...], page: int) -> float:
    return 0.0 if page <= 0 else turns[min(page, len(turns)) - 1]


def fit(w: int, h: int, box_w: int, box_h: int) -> tuple[int, int]:
    """Largest size with the aspect of ``w`` x ``h`` inside the box."""
    scale = min(box_w / w, box_h / h)
    return max(1, round(w * scale)), max(1, round(h * scale))


def wrap_words(text: str, measure, width: int) -> list[str]:
    """Greedy line wrap; ``measure(s)`` returns the rendered width of s.
    A word wider than ``width`` gets a line of its own."""
    lines: list[str] = []
    for word in text.split():
        if lines and measure(lines[-1] + " " + word) <= width:
            lines[-1] += " " + word
        else:
            lines.append(word)
    return lines


# ---------------------------------------------------------------------------
# Audio device
# ---------------------------------------------------------------------------

# The Pi's 3.5 mm jack, which ALSA calls "bcm2835 Headphones".
JACK_HINTS = ("headphones",)


def pick_audio_device() -> str | None:
    """Name of the 3.5 mm jack, or None for SDL's default device.
    READALONGBOX_AUDIO_DEVICE forces a device by name."""
    forced = os.environ.get("READALONGBOX_AUDIO_DEVICE")
    if forced:
        return forced
    if get_audio_device_names is None:
        return None
    try:
        names = get_audio_device_names(False)
    except pygame.error:
        return None
    print(f"[init] audio devices: {names}", flush=True)
    for name in names or ():
        if any(h in name.lower() for h in JACK_HINTS):
            return name
    return None


# ---------------------------------------------------------------------------
# RFID
# ---------------------------------------------------------------------------

# PC/SC pseudo-APDU "Get Data, UID", understood by the ACR122U and other
# CCID contactless readers.
GET_UID_APDU = [0xFF, 0xCA, 0x00, 0x00, 0x00]


def uid_from_response(data: list[int], sw1: int, sw2: int) -> str | None:
    if (sw1, sw2) != (0x90, 0x00) or not data:
        return None
    return "".join(f"{b:02X}" for b in data)


def tag_reader(found: list):
    """The PC/SC reader to poll for tags, from the readers pcscd lists: the
    first whose name says PICC, the contactless slot, else the first that
    is not a SAM slot. The ACR1552 lists its SAM slot before its PICC
    slot, and polling the SAM slot finds no tag."""
    for reader in found:
        if "PICC" in str(reader):
            return reader
    for reader in found:
        if "SAM" not in str(reader):
            return reader
    return None


class TagReader(threading.Thread):
    """Poll the contactless PC/SC reader (``tag_reader``) and queue the UID
    of each tag as it is placed. A tag left on the reader is queued once."""

    POLL_SECONDS = 0.25

    def __init__(self):
        super().__init__(name="tag-reader", daemon=True)
        self.tags: queue.Queue[str] = queue.Queue()
        self.status = "starting"
        self.last_uid: str | None = None

    def run(self):
        present = None
        while True:
            uid = self._poll()
            if uid and uid != present:
                self.last_uid = uid
                self.tags.put(uid)
            present = uid
            time.sleep(self.POLL_SECONDS if self.status.startswith("reader") else 2.0)

    def _poll(self) -> str | None:
        try:
            found = pcsc_readers()
        except Exception as e:  # pcscd not running raises its own types
            self.status = f"no pcscd ({type(e).__name__})"
            return None
        reader = tag_reader(found)
        if reader is None:
            self.status = "no reader"
            return None
        self.status = f"reader {reader}"
        try:
            conn = reader.createConnection()
            conn.connect()
        except Exception:  # NoCardException and friends: no tag present
            return None
        try:
            return uid_from_response(*conn.transmit(GET_UID_APDU))
        except Exception:
            return None
        finally:
            try:
                conn.disconnect()
            except Exception:
                pass


def tag_action(book: Book | None, playing: Book | None, finished: bool) -> str:
    """What placing the tag of ``book`` does: "open" it, "toggle" pause when
    it is the book playing, or "unknown" when no book has the tag."""
    if book is None:
        return "unknown"
    if playing is not None and book.path == playing.path and not finished:
        return "toggle"
    return "open"


def tone(frequencies: tuple[float, ...], seconds: float, rate: int) -> bytes:
    """16-bit stereo PCM of the frequencies played one after the other."""
    samples = array.array("h")
    n = int(seconds * rate)
    fade = max(1, int(0.01 * rate))
    for f in frequencies:
        for i in range(n):
            env = min(1.0, i / fade, (n - i) / fade)
            v = int(8000 * env * math.sin(2 * math.pi * f * i / rate))
            samples.extend((v, v))
    return samples.tobytes()


# ---------------------------------------------------------------------------
# Buttons
# ---------------------------------------------------------------------------

# Arcade buttons, BCM numbering: (microswitch pin, LED pin). The switch's
# COM goes to ground and NO to the pin, which has its pull-up enabled. The
# LED pins drive a transistor or ULN2803 channel each; a GPIO pin cannot
# power the lamps itself. Pins 18 to 21 are left free for an I2S amplifier.
BUTTONS = {
    "play": (17, 5),
    "prev": (27, 6),
    "next": (22, 13),
    "stop": (23, 26),
}
# Volume levels of the recording below the jack's cap, quietest first, and
# the pitch of the tone that plays each one when the volume key is pressed
# while no book plays.
VOLUME_DB = (-24.0, -18.0, -12.0, -6.0, 0.0)
VOLUME_PITCHES = (523.0, 587.0, 659.0, 784.0, 880.0)
VOLUME_DEFAULT = 3


def volume_gain(level: int) -> float:
    """The mixer volume, 0 to 1, of VOLUME_DB[level]."""
    return 10 ** (VOLUME_DB[level] / 20)


BUTTON_KEYS = {
    "play": pygame.K_SPACE,
    "prev": pygame.K_LEFT,
    "next": pygame.K_RIGHT,
    "stop": pygame.K_BACKSPACE,
}


def led_states(reading: bool, paused: bool, finished: bool) -> dict[str, str]:
    """"on", "off" or "blink" per button: lit while pressing it does
    something, and the play button blinks while the book is paused."""
    if not reading or finished:
        return dict.fromkeys(BUTTONS, "off")
    states = dict.fromkeys(BUTTONS, "on")
    if paused:
        states["play"] = "blink"
    return states


class ButtonPanel:
    """The arcade buttons and their LEDs. Presses arrive on gpiozero's
    threads and are queued for the main loop."""

    def __init__(self, presses: queue.Queue):
        self.presses = presses
        self._devices: list = []
        self._leds: dict = {}
        self._shown: dict[str, str] = {}
        try:
            for name, (switch_pin, led_pin) in BUTTONS.items():
                button = gpiozero.Button(switch_pin, pull_up=True, bounce_time=0.05)
                button.when_pressed = lambda name=name: self.presses.put(name)
                self._devices.append(button)
                self._leds[name] = gpiozero.LED(led_pin)
                self._devices.append(self._leds[name])
            self.status = "ok"
        except Exception as e:  # no GPIO on this machine, or a pin is taken
            self.close()
            self.status = f"unavailable ({type(e).__name__}: {e})"

    def show(self, states: dict[str, str], book: Book | None = None, page: int = 0,
             volume: int = VOLUME_DEFAULT):
        for name, state in states.items():
            led = self._leds.get(name)
            if led is None or self._shown.get(name) == state:
                continue
            if state == "on":
                led.on()
            elif state == "blink":
                led.blink(on_time=0.5, off_time=0.5)
            else:
                led.off()
            self._shown[name] = state

    def close(self):
        for device in self._devices:
            device.close()
        self._devices.clear()
        self._leds.clear()


# Stream Deck Mini keys, numbered from the top left, row by row, laid out
# for a child of three: the book's cover, quieter and louder on the top
# row, and play alone in the middle of the bottom row, nearest the child.
# The keys left out stay black. Paging and stop are on the keyboard.
DECK_KEYS = {0: "cover", 1: "quieter", 2: "louder", 3: "prev", 4: "page", 5: "next"}
DECK_KEY_COUNT = 6
DECK_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
ICON_COLORS = {"play": (80, 200, 120), "prev": (90, 160, 255),
               "next": (90, 160, 255), "stop": (240, 90, 90)}
ICON_OFF = (60, 60, 70)


ICON_SHAPES = {
    "play": [("poly", ((0.33, 0.22), (0.33, 0.78), (0.79, 0.5)))],
    "pause": [("rect", (0.28, 0.24, 0.43, 0.76)), ("rect", (0.57, 0.24, 0.72, 0.76))],
    "prev": [("rect", (0.22, 0.24, 0.32, 0.76)),
             ("poly", ((0.78, 0.24), (0.78, 0.76), (0.36, 0.5)))],
    "next": [("rect", (0.68, 0.24, 0.78, 0.76)),
             ("poly", ((0.22, 0.24), (0.22, 0.76), (0.64, 0.5)))],
    "stop": [("rect", (0.27, 0.27, 0.73, 0.73))],
}
# The deck's key faces are drawn this many times larger and scaled down,
# since ImageDraw draws without anti-aliasing.
DECK_SUPERSAMPLE = 4
DECK_BOOK_COLOR = (240, 150, 50)
DECK_VOLUME_COLOR = (30, 170, 200)
# The brightness of a grayed-out key, which a child should still see is there.
DECK_GRAY_LEVEL = 0.45
# One breath of the cover key that invites a press, and the faces per breath:
# 20 a second, within the 30 frames a second of the main loop.
DECK_PULSE_SECS = 2.0
DECK_PULSE_STEPS = 40
# The cover key's breath: from the whole cover shrunk to DECK_COVER_REST of
# the key, in a black border, to DECK_COVER_ZOOM times into the top of the
# cover, where the title is.
DECK_COVER_REST = 0.85
DECK_COVER_ZOOM = 1.6


def deck_pulse(now: float) -> float:
    """How far into its breath, 0 to 1 and back, the inviting cover key is,
    in DECK_PULSE_STEPS steps, so that the faces can be cached."""
    step = int(now / DECK_PULSE_SECS * DECK_PULSE_STEPS) % DECK_PULSE_STEPS
    return round((1 - math.cos(2 * math.pi * step / DECK_PULSE_STEPS)) / 2, 3)


def _draw_symbol(d, icon: str, size: int, fill, round_px: int = 0,
                 dx: float = 0, dy: float = 0, scale: float = 1.0):
    """The shapes of ICON_SHAPES[icon] in a square of ``size`` pixels,
    scaled about its centre and moved by (dx, dy); ``round_px`` rounds the
    corners, which grows the triangles by that much."""
    def pt(x, y):
        return (((x - 0.5) * scale + 0.5) * size + dx, ((y - 0.5) * scale + 0.5) * size + dy)

    for kind, xy in ICON_SHAPES[icon]:
        if kind == "rect":
            box = (*pt(xy[0], xy[1]), *pt(xy[2], xy[3]))
            d.rounded_rectangle(box, radius=round_px, fill=fill)
            continue
        points = [pt(x, y) for x, y in xy]
        d.polygon(points, fill=fill)
        if round_px:
            d.line([*points, points[0]], fill=fill, width=2 * round_px, joint="curve")
            for x, y in points:
                d.ellipse((x - round_px, y - round_px, x + round_px, y + round_px), fill=fill)


def draw_icon(icon: str, color: tuple, size: int):
    """A PIL image of the "play", "pause", "prev", "next" or "stop" symbol
    on black, with square corners for the 1-bit PaPiRus panel."""
    img = Image.new("RGB", (size, size), "black")
    _draw_symbol(ImageDraw.Draw(img), icon, size, color)
    return img


def _mix(a: tuple, b: tuple, t: float) -> tuple:
    return tuple(round(x + (y - x) * t) for x, y in zip(a, b, strict=True))


def _deck_tile(size: int, top: tuple, bottom: tuple, rim: tuple, gloss: float):
    """A rounded tile on black, shaded from ``top`` to ``bottom``, with a
    ``rim`` outline and a white highlight of opacity ``gloss`` over its
    upper half, and the tile's mask. ``size`` is the supersampled size."""
    inset, radius = round(size * 0.04), round(size * 0.22)
    box = (inset, inset, size - 1 - inset, size - 1 - inset)
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle(box, radius=radius, fill=255)
    shade = Image.linear_gradient("L").resize((size, size))
    tile = Image.composite(Image.new("RGB", (size, size), bottom),
                           Image.new("RGB", (size, size), top), shade)
    img = Image.new("RGB", (size, size), "black")
    img.paste(tile, mask=mask)
    if gloss:
        shine = Image.new("L", (size, size), 0)
        ImageDraw.Draw(shine).ellipse((size * 0.08, -size * 0.38, size * 0.92, size * 0.44),
                                      fill=255)
        shine = ImageChops.multiply(shine, mask).point(lambda v: round(v * gloss))
        img.paste((255, 255, 255), mask=shine)
    ImageDraw.Draw(img).rounded_rectangle(box, radius=radius, outline=rim,
                                          width=max(1, round(size * 0.015)))
    return img, mask


def _drop_shadow(img, shape, size: int, opacity: float):
    """Darkens ``img`` under the L image ``shape``, blurred and moved down."""
    shadow = shape.filter(ImageFilter.GaussianBlur(size * 0.025))
    shadow = ImageChops.offset(shadow, 0, round(size * 0.035)).point(lambda v: round(v * opacity))
    img.paste((0, 0, 0), mask=shadow)


@functools.lru_cache(maxsize=64)
def deck_key_image(icon: str, color: tuple, size: int, held: bool = False, glow: float = 0.0):
    """A Stream Deck key face: the symbol in white on a glossy tile of
    ``color``, or in grey on a flat dark tile when ``color`` is ICON_OFF;
    ``held`` draws the tile pressed in, and ``glow``, 0 to 1, brightens the
    tile and grows the symbol, a step of a breath (``deck_pulse``). Cached,
    since a breath cycles through DECK_PULSE_STEPS faces."""
    s = size * DECK_SUPERSAMPLE
    lit = color != ICON_OFF
    if not lit:
        img, _ = _deck_tile(s, (58, 62, 78), (30, 32, 42), (74, 78, 96), 0.06)
        fill = (104, 110, 128)
    elif held:
        img, _ = _deck_tile(s, _mix(color, (0, 0, 0), 0.55), _mix(color, (0, 0, 0), 0.2),
                            _mix(color, (0, 0, 0), 0.4), 0)
        fill = (235, 235, 235)
    else:
        img, _ = _deck_tile(s, _mix(color, (255, 255, 255), 0.3 + 0.35 * glow),
                            _mix(color, (0, 0, 0), 0.45 - 0.3 * glow),
                            _mix(color, (255, 255, 255), 0.5 + 0.5 * glow), 0.28)
        fill = (255, 255, 255)
    dy, scale = (s * 0.02, 0.92) if held else (0, 1.0 + 0.1 * glow)
    shape = Image.new("L", (s, s), 0)
    _draw_symbol(ImageDraw.Draw(shape), icon, s, 255, round(s * 0.035), dy=dy, scale=scale)
    if lit and not held:
        _drop_shadow(img, shape, s, 0.55)
    img.paste(fill, mask=shape)
    return img.resize((size, size), Image.LANCZOS)


@functools.lru_cache(maxsize=4)
def _deck_cover_source(path: Path, size: int):
    """The cover cut square at the size of the key's deepest zoom, decoded
    once rather than for each step of a breath."""
    side = round(size * DECK_COVER_ZOOM)
    return ImageOps.fit(Image.open(path).convert("RGB"), (side, side), Image.LANCZOS)


@functools.lru_cache(maxsize=128)
def deck_cover_image(path: Path | None, size: int, held: bool = False,
                     badge: str | None = None, zoom: float = 1.0):
    """The cover key's face: the book's cover filling the key, or
    ``deck_book_image`` for a book without one, magnified ``zoom`` times
    towards the middle of its top edge, or shrunk to ``zoom`` of the key
    about its centre when ``zoom`` is below 1, darkened while ``held``, and with
    ``badge``, "play" or "pause", in a green disc in the bottom-right
    corner. Cached, since a waiting book's breath cycles through
    DECK_PULSE_STEPS zooms."""
    img = None
    if path is not None:
        try:
            big = max(size, round(size * zoom))
            img = _deck_cover_source(path, size).resize((big, big), Image.LANCZOS)
            left = (big - size) // 2
            img = _rounded(img.crop((left, 0, left + size, size)))
        except Exception as e:  # Pillow raises more than OSError
            print(f"[deck] {path}: {e}", flush=True)
    if img is None:
        img = deck_book_image(size)
    if held:
        img = img.point(lambda v: v * 6 // 10)
    if zoom < 1.0:
        small = max(1, round(size * zoom))
        out = Image.new("RGB", (size, size), "black")
        out.paste(img.resize((small, small), Image.LANCZOS),
                  ((size - small) // 2, (size - small) // 2))
        img = out
    if badge is None:
        return img
    s = size * DECK_SUPERSAMPLE
    disc = (0.55 * s, 0.55 * s, 0.95 * s, 0.95 * s)
    shape = Image.new("L", (s, s), 0)
    ImageDraw.Draw(shape).ellipse(disc, fill=255)
    symbol = Image.new("L", (s, s), 0)
    # Into the disc's centre at 0.75, scaled to fit inside it.
    _draw_symbol(ImageDraw.Draw(symbol), badge, s, 255, round(s * 0.012),
                 dx=0.25 * s, dy=0.25 * s, scale=0.36)
    layer = Image.new("RGB", (s, s), "black")
    ImageDraw.Draw(layer).ellipse(disc, fill=ICON_COLORS["play"], outline=(255, 255, 255),
                                  width=round(s * 0.022))
    layer.paste((255, 255, 255), mask=symbol)
    small_shape = shape.resize((size, size), Image.LANCZOS)
    img = img.copy()
    img.paste(layer.resize((size, size), Image.LANCZOS), mask=small_shape)
    return img


@functools.lru_cache(maxsize=16)
def deck_page_image(page: int, count: int, size: int):
    """The face of the key between previous and next: the page or chapter
    playing, ``page`` counted from 1, large, and ``count`` small under it,
    on a flat dark tile, since the key is not pressed."""
    s = size * DECK_SUPERSAMPLE
    img, _ = _deck_tile(s, (58, 62, 78), (30, 32, 42), (74, 78, 96), 0)
    d = ImageDraw.Draw(img)
    _draw_centered(d, (s * 0.5, s * 0.42), str(page),
                   _deck_font(round(s * (0.5 if page < 10 else 0.4))), (255, 255, 255))
    _draw_centered(d, (s * 0.5, s * 0.78), f"/ {count}", _deck_font(round(s * 0.17)),
                   (160, 166, 184))
    return img.resize((size, size), Image.LANCZOS)


@functools.lru_cache(maxsize=4)
def deck_book_image(size: int):
    """The cover key's face for a book without a cover: an open book on an
    orange tile."""
    s = size * DECK_SUPERSAMPLE
    c = DECK_BOOK_COLOR
    img, _ = _deck_tile(s, _mix(c, (255, 255, 255), 0.3), _mix(c, (0, 0, 0), 0.45),
                        _mix(c, (255, 255, 255), 0.5), 0.28)

    def pts(*xy):
        return [(x * s, y * s) for x, y in xy]

    left = pts((0.5, 0.36), (0.2, 0.3), (0.2, 0.7), (0.5, 0.76))
    right = pts((0.5, 0.36), (0.8, 0.3), (0.8, 0.7), (0.5, 0.76))
    shape = Image.new("L", (s, s), 0)
    sd = ImageDraw.Draw(shape)
    sd.polygon(left, fill=255)
    sd.polygon(right, fill=255)
    _drop_shadow(img, shape, s, 0.55)
    d = ImageDraw.Draw(img)
    d.polygon(left, fill=(255, 255, 255))
    d.polygon(right, fill=(245, 240, 230))
    line, ink = max(2, round(s * 0.018)), _mix(c, (90, 90, 90), 0.5)
    for i in range(4):
        y = 0.4 + i * 0.075
        d.line(pts((0.26, y - 0.01), (0.44, y + 0.015)), fill=ink, width=line)
        d.line(pts((0.56, y + 0.015), (0.74, y - 0.01)), fill=ink, width=line)
    d.line(pts((0.5, 0.36), (0.5, 0.76)), fill=_mix(c, (0, 0, 0), 0.3), width=line)
    return img.resize((size, size), Image.LANCZOS)



@functools.lru_cache(maxsize=8)
def deck_volume_image(direction: str, size: int, held: bool = False):
    """The face of the "louder" key, a big speaker sending out three big
    sound waves, or of the "quieter" key, a small speaker without any."""
    s = size * DECK_SUPERSAMPLE
    c = DECK_VOLUME_COLOR
    if held:
        img, _ = _deck_tile(s, _mix(c, (0, 0, 0), 0.55), _mix(c, (0, 0, 0), 0.2),
                            _mix(c, (0, 0, 0), 0.4), 0)
    else:
        img, _ = _deck_tile(s, _mix(c, (255, 255, 255), 0.3), _mix(c, (0, 0, 0), 0.45),
                            _mix(c, (255, 255, 255), 0.5), 0.28)
    loud = direction == "louder"
    scale, cx, cy = (1.0, 0.36, 0.5) if loud else (0.55, 0.5, 0.5)
    dy = s * 0.02 if held else 0

    def pt(x, y):
        return ((cx + (x - 0.36) * scale) * s, (cy + (y - 0.5) * scale) * s + dy)

    shape = Image.new("L", (s, s), 0)
    d = ImageDraw.Draw(shape)
    d.rounded_rectangle((*pt(0.12, 0.38), *pt(0.25, 0.62)), radius=round(s * 0.02 * scale),
                        fill=255)
    d.polygon([pt(0.22, 0.38), pt(0.44, 0.2), pt(0.44, 0.8), pt(0.22, 0.62)], fill=255)
    if loud:
        for i in range(3):
            r = s * (0.14 + 0.12 * i)
            x, y = pt(0.44, 0.5)
            d.arc((x - r, y - r, x + r, y + r), -50, 50, fill=255, width=round(s * 0.055))
    if not held:
        _drop_shadow(img, shape, s, 0.55)
    img.paste((255, 255, 255), mask=shape)
    return img.resize((size, size), Image.LANCZOS)


def deck_icon(name: str, state: str, blink_on: bool) -> tuple[str, tuple]:
    """Symbol and colour for a control key: the play key shows pause while
    a book plays, and blinks its play symbol while the book is paused."""
    color = ICON_COLORS[name]
    if name == "play":
        if state == "on":
            return "pause", color
        if state == "blink":
            return "play", color if blink_on else ICON_OFF
        return "play", ICON_OFF
    return name, color if state == "on" else ICON_OFF



class StreamDeckPanel:
    """A Stream Deck as a child's control panel, laid out by DECK_KEYS.
    Without a book every key is black; with one, the keys that do
    something show it, and only those react. The cover is the play and
    pause key, with a badge saying which, and the key between previous and
    next shows the page or chapter playing. Key presses arrive on the
    library's reader thread and are queued for the main loop. A deck
    plugged in later is found within RETRY_SECONDS; one unplugged is
    dropped and looked for again."""

    RETRY_SECONDS = 5.0
    BRIGHTNESS = 60

    def __init__(self, presses: queue.Queue, transport: str | None = None):
        self.presses = presses
        self.transport = transport
        self.deck = None
        self.status = "no deck"
        self._shown: dict[int, tuple] = {}
        self._held: set[int] = set()
        self._active: set[str] = set()
        self._tried_at = 0.0
        self._connect()

    def _connect(self):
        self._tried_at = time.monotonic()
        try:
            decks = DeviceManager(self.transport).enumerate()
        except Exception as e:  # no hidapi backend
            self.status = f"unavailable ({type(e).__name__}: {e})"
            return
        decks = [d for d in decks if d.is_visual() and d.key_count() >= DECK_KEY_COUNT]
        decks.sort(key=lambda d: d.deck_type() != "Stream Deck Mini")
        if not decks:
            self.status = "no deck"
            return
        deck = decks[0]
        try:
            deck.open()
            deck.reset()
            deck.set_brightness(self.BRIGHTNESS)
            deck.set_key_callback(self._on_key)
        except Exception as e:
            self.status = f"cannot open ({type(e).__name__}: {e})"
            try:
                deck.close()
            except Exception:
                pass
            return
        self.deck = deck
        self._shown = {}
        self._active = set()
        self.status = deck.deck_type()
        print(f"[deck] {self.status}", flush=True)

    def _on_key(self, _deck, key: int, pressed: bool):
        name = DECK_KEYS.get(key)
        if not pressed:
            self._held.discard(key)
        elif name in self._active:
            self._held.add(key)
            self.presses.put("play" if name == "cover" else name)

    def show(self, states: dict[str, str], book: Book | None = None, page: int = 0,
             volume: int = VOLUME_DEFAULT):
        if self.deck is None:
            if time.monotonic() - self._tried_at >= self.RETRY_SECONDS:
                self._connect()
            if self.deck is None:
                return
        if not self.deck.connected():
            self.close()
            return
        wants = self._wants(states, book, page, volume)
        self._active = {DECK_KEYS[key] for key, want in wants.items()
                        if want[0] not in ("blank", "gray", "page")}
        for key, want in wants.items():
            if self._shown.get(key) == want:
                continue
            try:
                self.deck.set_key_image(key, PILHelper.to_native_format(
                    self.deck, self._render(want)))
            except Exception as e:  # unplugged mid-write
                print(f"[deck] {type(e).__name__}: {e}", flush=True)
                self.close()
                return
            self._shown[key] = want

    def _wants(self, states: dict[str, str], book: Book | None, page: int,
               volume: int) -> dict:
        """What each key shows, as the arguments of its face: ("blank",)
        for a key that does nothing in this book, and ("gray", face) for one
        that does nothing until something changes: quieter and louder at
        either end of VOLUME_DB, and next on the last page. Previous, next
        and the page number show only in a book with pages or chapters."""
        glow = deck_pulse(time.monotonic())
        wants = {}
        for key in range(DECK_KEY_COUNT):
            name = DECK_KEYS.get(key)
            held = key in self._held
            want: tuple = ("blank",)
            if book is None or name is None:
                pass
            elif name == "cover":
                # The cover plays and pauses; while the book waits for play
                # it breathes, from DECK_COVER_REST to DECK_COVER_ZOOM.
                badge = {"on": "pause", "blink": "play"}.get(states["play"])
                zoom = 1.0
                if states["play"] == "blink" and not held:
                    zoom = round(DECK_COVER_REST + (DECK_COVER_ZOOM - DECK_COVER_REST) * glow, 3)
                want = (name, book.cover, held, badge, zoom)
            elif name in ("quieter", "louder"):
                want = ("volume", name, held)
                if volume == (0 if name == "quieter" else len(VOLUME_DB) - 1):
                    want = ("gray", ("volume", name, False))
            elif name == "page" and book.page_count > 1:
                want = ("page", page + 1, book.page_count)
            elif name in ("prev", "next") and states[name] != "off" and book.page_count > 1:
                want = (name, name, ICON_COLORS[name], held, 0.0)
                if name == "next" and page + 1 >= book.page_count:
                    want = ("gray", (name, name, ICON_COLORS[name], False, 0.0))
            wants[key] = want
        return wants

    def _render(self, want: tuple):
        size = self.deck.key_image_format()["size"][0]
        name, *rest = want
        if name == "blank":
            return PILHelper.create_image(self.deck)
        if name == "gray":
            return deck_grayed(self._render(rest[0]))
        if name == "cover":
            return deck_cover_image(rest[0], size, *rest[1:])
        if name == "page":
            return deck_page_image(*rest, size)
        if name == "volume":
            return deck_volume_image(rest[0], size, rest[1])
        icon, color, held, glow = rest
        return deck_key_image(icon, color, size, held, glow)

    def close(self):
        if self.deck is not None:
            try:
                self.deck.reset()
                self.deck.close()
            except Exception:
                pass
        self.deck = None
        self._active = set()
        self.status = "no deck"


def deck_grayed(img):
    """``img`` in gray at DECK_GRAY_LEVEL of its brightness, the face of a
    key that does nothing until something changes."""
    gray = ImageOps.grayscale(img).point(lambda v: round(v * DECK_GRAY_LEVEL))
    return gray.convert("RGB")


def _rounded(img):
    """``img`` with its corners cut round, as the deck's tiles are."""
    s = DECK_SUPERSAMPLE
    mask = Image.new("L", (img.width * s, img.height * s), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, mask.width - 1, mask.height - 1),
                                           radius=round(mask.width * 0.18), fill=255)
    out = Image.new("RGB", img.size, "black")
    out.paste(img.convert("RGB"), mask=mask.resize(img.size, Image.LANCZOS))
    return out


def _deck_font(size: int):
    try:
        return ImageFont.truetype(DECK_FONT, size)
    except OSError:
        return ImageFont.load_default()


def _draw_centered(draw, xy: tuple[float, float], text: str, font, fill):
    # Pillow takes anchor= only for TrueType fonts, not the bitmap fallback.
    if isinstance(font, ImageFont.FreeTypeFont):
        draw.text(xy, text, font=font, fill=fill, anchor="mm")
    else:
        draw.text(xy, text, font=font, fill=fill)


# The Pi Supply PaPiRus ePaper HAT with the 2.7" panel. Its four buttons sit
# along the panel's top edge (y = 0); each entry is the button's BCM pin and
# the x of its centre on the panel, measured on the test board. Left to right
# they are the controls of the Stream Deck's bottom row, on pins 21, 20, 26
# and 16 with the buttons on top.
PAPIRUS_BUTTONS = {
    "stop": (21, 27),
    "prev": (20, 78),
    "play": (26, 128),
    "next": (16, 178),
}
PAPIRUS_PRODUCT = "PaPiRus ePaper HAT"
PAPIRUS_FB_NAME = "repaperdrmfb"
HAT_DIR = Path("/proc/device-tree/hat")
GRAPHICS_DIR = Path("/sys/class/graphics")
PAPIRUS_ICON = 40


def papirus_hat_present(hat_dir: Path | None = None) -> bool:
    """Whether the HAT EEPROM, as the firmware reads it, names a PaPiRus."""
    try:
        product = ((hat_dir or HAT_DIR) / "product").read_bytes()
    except OSError:
        return False
    return product.rstrip(b"\0").decode(errors="replace").startswith(PAPIRUS_PRODUCT)


def papirus_frame(states: dict[str, str], book: Book | None, page: int,
                  pressed: str | None, size: tuple[int, int]):
    """The panel's picture as a 1-bit PIL image: a control icon under each
    button, the last button pressed inverted, and the cover and page."""
    w, h = size
    img = Image.new("L", size, 255)
    for name, (_pin, x) in PAPIRUS_BUTTONS.items():
        icon, _ = deck_icon(name, states[name], True)
        shade = 255 if states[name] != "off" else 110
        cell = draw_icon(icon, (shade,) * 3, PAPIRUS_ICON).convert("L")
        if name != pressed:
            cell = ImageOps.invert(cell)
        img.paste(cell, (x - PAPIRUS_ICON // 2, 2))
    draw = ImageDraw.Draw(img)
    top = PAPIRUS_ICON + 6
    draw.line([(0, top), (w, top)], fill=0)
    if book is None:
        _draw_centered(draw, (w / 2, (top + h) / 2 - 12), "readalongbox", _deck_font(22), 0)
        _draw_centered(draw, (w / 2, (top + h) / 2 + 16), "Place a book on the reader",
                       _deck_font(13), 0)
        return img.convert("1")
    box = (w * 2 // 5, h - top - 8)
    if book.cover is not None:
        try:
            cover = Image.open(book.cover).convert("L")
            cover = cover.resize(fit(*cover.size, *box))
            img.paste(cover, (4 + (box[0] - cover.width) // 2, top + 4))
        except Exception as e:  # Pillow raises more than OSError
            print(f"[papirus] {book.cover}: {e}", flush=True)
    right = (box[0] + 8 + w) / 2
    title_font = _deck_font(14)
    title = wrap_words(book.title, title_font.getlength, w - box[0] - 16)[:2]
    for i, line in enumerate(title):
        _draw_centered(draw, (right, top + 14 + i * 17), line, title_font, 0)
    if book.page_count > 1:
        _draw_centered(draw, (right, top + 72), str(page + 1), _deck_font(44), 0)
        _draw_centered(draw, (right, top + 108), f"/ {book.page_count}", _deck_font(18), 0)
    return img.convert("1")


# The fb ioctls and fb_var_screeninfo.activate, from <linux/fb.h>.
FBIOGET_VSCREENINFO = 0x4600
FBIOPUT_VSCREENINFO = 0x4601
FB_ACTIVATE_FORCE = 0x80
FB_VAR_ACTIVATE = 84  # byte offset in fb_var_screeninfo, which is 160 bytes
FB_VAR_SIZE = 160


def framebuffer_flush(f) -> None:
    """Make the repaper driver draw what was written to its framebuffer.
    The driver draws on a mode set and not on write(), so this sets the
    framebuffer's own mode again, forced. Nothing else turns the panel on
    when the text console is on an HDMI framebuffer."""
    f.flush()
    var = bytearray(FB_VAR_SIZE)
    fcntl.ioctl(f, FBIOGET_VSCREENINFO, var)
    activate = struct.unpack_from("I", var, FB_VAR_ACTIVATE)[0]
    struct.pack_into("I", var, FB_VAR_ACTIVATE, activate | FB_ACTIVATE_FORCE)
    fcntl.ioctl(f, FBIOPUT_VSCREENINFO, var)


def framebuffer_bytes(img, stride: int) -> bytes:
    """``img`` as XRGB8888 rows of ``stride`` bytes. The repaper driver
    shows XRGB white as black on the PaPiRus 2.7" panel, so the picture
    is inverted to show as drawn."""
    w, h = img.size
    row = w * 4
    data = ImageOps.invert(img.convert("L")).convert("RGB").tobytes("raw", "BGRX")
    if stride == row:
        return data
    pad = bytes(stride - row)
    return b"".join(data[y * row:(y + 1) * row] + pad for y in range(h))


class PapirusPanel:
    """The PaPiRus HAT as a control panel, laid out as the Stream Deck's
    control row: four buttons, with the icons, cover and page number on the
    e-ink panel. The panel is the framebuffer of the kernel's repaper
    driver, which kiosk-papirus.service loads at boot; one that
    appears after start is found within RETRY_SECONDS. Every press redraws
    the panel, so a press shows even where it changes nothing else."""

    RETRY_SECONDS = 5.0

    def __init__(self, presses: queue.Queue, graphics_dir: Path | None = None,
                 dev_dir: Path = Path("/dev")):
        self.presses = presses
        self.graphics_dir = graphics_dir or GRAPHICS_DIR
        self.dev_dir = dev_dir
        self.fb: Path | None = None
        self.stride = 0
        self.size = (0, 0)
        self._buttons: list = []
        self._pressed: tuple[str | None, int] = (None, 0)
        self._shown: tuple | None = None
        self._tried_at = 0.0
        self.buttons_status = "ok"
        try:
            for name, (pin, _x) in PAPIRUS_BUTTONS.items():
                # The HAT pulls the button lines up and a press pulls them
                # low. On the test board presses did not register with the
                # Pi's pull-up enabled and did with its pull-down, so the
                # device is active-high and a press is a deactivation.
                button = gpiozero.DigitalInputDevice(pin, pull_up=False, bounce_time=0.05)
                button.when_deactivated = lambda name=name: self._on_press(name)
                self._buttons.append(button)
        except Exception as e:  # no GPIO on this machine, or a pin is taken
            self._close_buttons()
            self.buttons_status = f"buttons unavailable ({type(e).__name__}: {e})"
        self._find_display()

    @property
    def status(self) -> str:
        display = f"{self.size[0]}x{self.size[1]}" if self.fb else "no display"
        return f"{display}, {self.buttons_status}"

    def _on_press(self, name: str):
        self._pressed = (name, self._pressed[1] + 1)
        self.presses.put(name)

    def _find_display(self):
        self._tried_at = time.monotonic()
        for d in sorted(self.graphics_dir.glob("fb*")):
            try:
                if (d / "name").read_text().strip() != PAPIRUS_FB_NAME:
                    continue
                self.stride = int((d / "stride").read_text())
                w, h = (d / "virtual_size").read_text().strip().split(",")
            except (OSError, ValueError):
                continue
            self.size = (int(w), int(h))
            self.fb = self.dev_dir / d.name
            self._shown = None
            print(f"[papirus] {self.fb} {self.size[0]}x{self.size[1]}", flush=True)
            return

    def show(self, states: dict[str, str], book: Book | None = None, page: int = 0,
             volume: int = VOLUME_DEFAULT):
        if self.fb is None:
            if time.monotonic() - self._tried_at >= self.RETRY_SECONDS:
                self._find_display()
            if self.fb is None:
                return
        pressed = self._pressed
        want = (tuple(states.items()), book.path if book else None, page, pressed)
        if want == self._shown:
            return
        frame = papirus_frame(states, book, page, pressed[0], self.size)
        try:
            with open(self.fb, "wb") as f:
                f.write(framebuffer_bytes(frame, self.stride))
                framebuffer_flush(f)
        except OSError as e:
            print(f"[papirus] {self.fb}: {e}", flush=True)
            self.fb = None
            return
        self._shown = want

    def _close_buttons(self):
        for button in self._buttons:
            button.close()
        self._buttons.clear()

    def close(self):
        # The e-ink panel keeps its picture without power.
        self._close_buttons()


# ---------------------------------------------------------------------------
# Playback
# ---------------------------------------------------------------------------

class Playback:
    """The recording of the open book, streamed by pygame.mixer.music.

    The position is ours to track: mixer.music.get_pos() counts from the
    last play() and not from the start of the file. Without an audio
    device the position follows the wall clock, so pages still turn."""

    def __init__(self, audio_ok: bool):
        self.audio_ok = audio_ok
        self.muted = False
        self.gain = 1.0
        self.paused = False
        self.end_after: float | None = None
        self._offset = 0.0
        self._wall_start = 0.0

    def start(self, book: Book, at: float = 0.0, paused: bool = False):
        """Plays ``book`` from ``at`` seconds, or holds it there, paused."""
        self.paused = paused
        self._offset = max(0.0, at)
        self.end_after = None
        if self.audio_ok:
            try:
                pygame.mixer.music.load(str(book.audio))
                # Silent until paused, so a held book plays no first samples.
                pygame.mixer.music.set_volume(0.0)
                pygame.mixer.music.play(start=self._offset)
                if paused:
                    pygame.mixer.music.pause()
                self._apply_gain()
                return
            except pygame.error as e:
                print(f"[play] {book.audio}: {e}", flush=True)
        # No sound: let the pages run on the clock and end a while after
        # the last turn, or the end of an audiobook.
        self._wall_start = time.monotonic()
        last = book.turns[-1] if book.turns else book.duration or 0.0
        self.end_after = last + 20.0

    def seek(self, book: Book, at: float):
        """Moves to ``at`` seconds, paused or playing as before."""
        self.start(book, at, paused=self.paused)

    def toggle_pause(self):
        self.paused = not self.paused
        if self.end_after is None:
            if self.paused:
                pygame.mixer.music.pause()
            else:
                pygame.mixer.music.unpause()
        elif self.paused:
            self._offset = self.position()
        else:
            self._wall_start = time.monotonic()

    def set_muted(self, muted: bool):
        self.muted = muted
        self._apply_gain()

    def set_gain(self, gain: float):
        self.gain = gain
        self._apply_gain()

    def _apply_gain(self):
        if self.audio_ok:
            pygame.mixer.music.set_volume(0.0 if self.muted else self.gain)

    def position(self) -> float:
        if self.end_after is not None:
            if self.paused:
                return self._offset
            return self._offset + time.monotonic() - self._wall_start
        return self._offset + max(0, pygame.mixer.music.get_pos()) / 1000.0

    def finished(self) -> bool:
        if self.paused:
            return False
        if self.end_after is not None:
            return self.position() >= self.end_after
        return not pygame.mixer.music.get_busy()

    def stop(self):
        self.paused = False
        if self.audio_ok:
            pygame.mixer.music.stop()
            # The open recording would keep the stick's mount busy.
            pygame.mixer.music.unload()


# ---------------------------------------------------------------------------
# Main app
# ---------------------------------------------------------------------------

FONT = "dejavusans,freesans,sans"
BG = (18, 22, 40)
FG = (240, 240, 250)
DIM = (150, 150, 175)
ACCENT = (255, 205, 80)


class Readalongbox:
    SUPERVISOR_WORD = "iddqd"
    CORNER_HOLD_SECONDS = 2.0
    CORNER_SIZE = 80
    TURN_SECONDS = 0.5     # page crossfade and counter pulse
    END_HOLD_SECONDS = 8.0  # last page stays up this long before the shelf
    RESCAN_SECONDS = 5.0
    COVER_CACHE = 12

    def __init__(self, headless: bool | None = None):
        if headless is None:
            headless = os.environ.get("READALONGBOX_HEADLESS", "0") == "1"
        self.headless = headless
        if headless:
            os.environ["SDL_VIDEODRIVER"] = "dummy"
        audio_buf = int(os.environ.get("READALONGBOX_AUDIO_BUFFER", "2048"))
        pygame.mixer.pre_init(44100, -16, 2, audio_buf)
        pygame.init()

        device = pick_audio_device()
        self.audio_ok = False
        try:
            pygame.mixer.quit()
            kwargs = dict(frequency=44100, size=-16, channels=2, buffer=audio_buf)
            if device:
                kwargs["devicename"] = device
            try:
                pygame.mixer.init(**kwargs)
            except (pygame.error, TypeError) as e:
                if device:
                    print(f"[init] mixer.init(device={device!r}) failed ({e!r}); "
                          "falling back to default", flush=True)
                pygame.mixer.init(44100, -16, 2, audio_buf)
                device = None
            self.audio_ok = True
            print(f"[init] audio: {pygame.mixer.get_init()} buf={audio_buf} "
                  f"device={device or 'default'}", flush=True)
        except pygame.error as e:
            print(f"[init] audio init failed: {e!r}", flush=True)

        self.renderer = None
        if not headless:
            self._init_display()
        else:
            print(f"[init] readalongbox v{__version__}, headless", flush=True)

        self.running = True
        self.in_panel = False
        self.supervisor_buffer = ""
        self.corner_held_since: float | None = None
        self._text_cache: dict = {}
        self._cover_cache: dict = {}
        self._panel_key = None
        self._panel_entries: list = []

        self.books: list[Book] = []
        self.errors: list[str] = []
        self.shelf_idx = 0
        self._rescanned_at = 0.0
        self._reported_errors: set[str] = set()
        self.rescan()

        self.state = "shelf"
        self.book: Book | None = None
        self.playback = Playback(self.audio_ok)
        self.bookmarks = Bookmarks(state_dir())
        self._bookmarked_at = 0.0
        self._bookmarked_paused = True
        self.volume_level = VOLUME_DEFAULT
        self.playback.set_gain(volume_gain(self.volume_level))
        self._volume_tones: dict[int, object] = {}
        self._invite_tex = None
        self.page = 0
        self.turned_at = 0.0
        self.finished_at: float | None = None
        self._page_tex = None
        self._prev_page_tex = None
        self.snd_unknown = None
        if self.audio_ok:
            rate = pygame.mixer.get_init()[0]
            self.snd_unknown = pygame.mixer.Sound(buffer=tone((660.0, 440.0), 0.15, rate))

        self.presses: queue.Queue[str] = queue.Queue()
        self.panels: list = []
        self.panel_notes: list[str] = []
        if DeviceManager is None:
            self.panel_notes.append("streamdeck not installed")
        else:
            self.panels.append(StreamDeckPanel(self.presses, os.environ.get(
                "READALONGBOX_DECK_TRANSPORT") or None))
        papirus = papirus_hat_present()
        if gpiozero is None:
            self.panel_notes.append("gpiozero not installed")
        elif papirus:
            self.panel_notes.append("ButtonPanel: off, the PaPiRus HAT uses GPIO 23 and 26")
        else:
            self.panels.append(ButtonPanel(self.presses))
        if papirus:
            if Image is None:
                self.panel_notes.append("PaPiRus HAT: Pillow not installed")
            else:
                self.panels.append(PapirusPanel(self.presses))
        print(f"[init] controls: {self.controls_status()}", flush=True)

        self.tag_reader = None
        if pcsc_readers is None:
            self.rfid_status = "pyscard not installed"
        else:
            self.tag_reader = TagReader()
            self.tag_reader.start()

    def _init_display(self):
        info = pygame.display.Info()
        phys = (info.current_w or 1280, info.current_h or 720)
        want_fullscreen = os.environ.get("READALONGBOX_WINDOWED", "0") == "0"
        if not want_fullscreen:
            phys = (min(phys[0], 1280), min(phys[1], 720))
        # Render at most 1080 lines and let the GPU scale to a 4K panel.
        cap = int(os.environ.get("READALONGBOX_LOGICAL_HEIGHT", "1080"))
        if phys[1] > cap:
            self.size = (int(cap * phys[0] / phys[1]), cap)
        else:
            self.size = phys
        print(f"[init] readalongbox v{__version__}, pygame {pygame.version.ver}, "
              f"driver={pygame.display.get_driver()}, physical={phys} "
              f"logical={self.size}", flush=True)

        self.window = Window(f"Readalongbox v{__version__}", size=phys,
                             fullscreen_desktop=want_fullscreen)
        try:
            self.renderer = Renderer(self.window, accelerated=1, vsync=False)
        except Exception:  # pygame._sdl2 raises its own error type, not pygame.error
            print("[init] hardware renderer unavailable, falling back", flush=True)
            self.renderer = Renderer(self.window, accelerated=-1, vsync=False)
        self.renderer.logical_size = self.size
        self.fullscreen = want_fullscreen
        pygame.mouse.set_visible(False)

        h = self.size[1]
        self.font_title = pygame.font.SysFont(FONT, int(h * 0.06), bold=True)
        self.font_card = pygame.font.SysFont(FONT, int(h * 0.05), bold=True)
        self.font_page = pygame.font.SysFont(FONT, int(h * 0.30), bold=True)
        self.font_small = pygame.font.SysFont(FONT, int(h * 0.08), bold=True)
        self.font_panel = pygame.font.SysFont(FONT, int(h * 0.04), bold=True)

    # ------------------------------------------------------------ library

    def rescan(self):
        selected = self.books[self.shelf_idx].path if self.books else None
        self.books, self.errors = load_library(books_roots())
        self._rescanned_at = time.monotonic()
        paths = [b.path for b in self.books]
        self.shelf_idx = paths.index(selected) if selected in paths else 0
        for e in self.errors:
            if e not in self._reported_errors:
                print(f"[books] {e}", flush=True)
        self._reported_errors = set(self.errors)

    # ------------------------------------------------------------ textures

    def text_texture(self, text: str, font, color=FG):
        key = (text, id(font), color)
        entry = self._text_cache.get(key)
        if entry is None:
            if len(self._text_cache) > 200:
                self._text_cache.clear()
            surf = font.render(text, True, color)
            entry = (Texture.from_surface(self.renderer, surf), *surf.get_size())
            self._text_cache[key] = entry
        return entry

    def image_texture(self, path: Path, box: tuple[int, int]):
        try:
            surf = pygame.image.load(str(path))
        except (pygame.error, OSError) as e:
            print(f"[image] {path}: {e}", flush=True)
            return None
        size = fit(*surf.get_size(), *box)
        try:
            surf = pygame.transform.smoothscale(surf, size)
        except ValueError:  # smoothscale takes only 24- and 32-bit surfaces
            surf = pygame.transform.scale(surf, size)
        return Texture.from_surface(self.renderer, surf), *size

    def cover_texture(self, book: Book, box: tuple[int, int]):
        key = (book.path, box)
        entry = self._cover_cache.get(key)
        if entry is None:
            entry = self.image_texture(book.cover, box) if book.cover else None
            if entry is None:
                entry = self._title_card(book, box)
            if len(self._cover_cache) >= self.COVER_CACHE:
                del self._cover_cache[next(iter(self._cover_cache))]
            self._cover_cache[key] = entry
        return entry

    def _title_card(self, book: Book, box: tuple[int, int]):
        w, h = int(box[1] * 0.75), box[1]
        hue = zlib.crc32(book.path.name.encode()) % 360
        color = pygame.Color(0)
        color.hsva = (hue, 55, 70, 100)
        surf = pygame.Surface((w, h))
        surf.fill(color)
        lines = wrap_words(book.title, lambda s: self.font_card.size(s)[0], int(w * 0.85))
        lh = self.font_card.get_linesize()
        y = (h - lh * len(lines)) // 2
        for line in lines:
            text = self.font_card.render(line, True, FG)
            surf.blit(text, ((w - text.get_width()) // 2, y))
            y += lh
        return Texture.from_surface(self.renderer, surf), w, h

    # ------------------------------------------------------------ reading

    def open_book(self, book: Book, paused: bool = True):
        """Opens ``book`` on its first page, or an audiobook where it was
        left. A book opened by its tag waits for play; one chosen on the
        shelf with play starts at once."""
        at = 0.0
        if book.audiobook:
            at = max(0.0, self.bookmarks.get(book) - RESUME_REWIND_SECS)
        print(f"[play] {book.title} ({book.path}) at {at:.0f} s", flush=True)
        self.book = book
        self.state = "reading"
        self.finished_at = None
        self.page = 0
        self._prev_page_tex = None
        self._page_tex = self._load_page(0)
        self.turned_at = time.monotonic()
        self.playback.start(book, at=at, paused=paused)
        self._bookmarked_at = time.monotonic()
        self._bookmarked_paused = paused

    def save_bookmark(self):
        """Writes where the open audiobook is, or forgets it once the book
        has played to the end, so the next scan starts from the top."""
        if self.book is None or not self.book.audiobook:
            return
        if self.finished_at is not None:
            self.bookmarks.clear(self.book)
        else:
            self.bookmarks.set(self.book, self.playback.position())
        self._bookmarked_at = time.monotonic()
        self._bookmarked_paused = self.playback.paused

    def close_book(self):
        self.save_bookmark()
        self.playback.stop()
        self.book = None
        self.state = "shelf"
        self._page_tex = self._prev_page_tex = None
        self.rescan()

    def _load_page(self, page: int):
        if self.renderer is None or not self.book.pages:
            return None
        return self.image_texture(self.book.pages[page], self.size)

    def _show_page(self, page: int):
        if page == self.page:
            return
        self.page = page
        self._prev_page_tex = self._page_tex
        self._page_tex = self._load_page(page)
        self.turned_at = time.monotonic()

    def goto_page(self, page: int):
        page = max(0, min(page, self.book.page_count - 1))
        self.finished_at = None
        self.playback.seek(self.book, page_start(self.book.turns, page))
        self._show_page(page)
        self.save_bookmark()

    def previous_page(self):
        into = self.playback.position() - page_start(self.book.turns, self.page)
        self.goto_page(self.page if into > 2.0 else self.page - 1)

    def skip(self, seconds: float):
        """Moves an audiobook ``seconds`` on, or back for a negative value,
        keeping it paused or playing."""
        self.finished_at = None
        self.playback.seek(self.book, max(0.0, self.playback.position() + seconds))

    def tick_reading(self):
        now = time.monotonic()
        if self.finished_at is None and self.playback.finished():
            self.finished_at = now
            self.save_bookmark()
        elif self.book.audiobook and (
                self.playback.paused != self._bookmarked_paused
                or (not self.playback.paused and now - self._bookmarked_at >= BOOKMARK_SECS)):
            self.save_bookmark()
        if self.finished_at is not None:
            if now - self.finished_at >= self.END_HOLD_SECONDS:
                self.close_book()
            return
        self._show_page(page_at(self.book.turns, self.playback.position()))

    # ------------------------------------------------------------ input

    def handle_tags(self):
        if self.tag_reader is None:
            return
        while True:
            try:
                uid = self.tag_reader.tags.get_nowait()
            except queue.Empty:
                return
            self.handle_tag(uid)

    def handle_tag(self, uid: str):
        book = book_for_tag(self.books, uid)
        if book is None:
            self.rescan()
            book = book_for_tag(self.books, uid)
        print(f"[rfid] tag {uid}: {book.title if book else 'unknown'}", flush=True)
        if self.in_panel:
            return
        action = tag_action(book, self.book, self.finished_at is not None)
        if action == "open":
            self.save_bookmark()
            self.playback.stop()
            self.open_book(book)
        elif action == "toggle":
            self.playback.toggle_pause()
        elif self.snd_unknown is not None and not self.playback.muted:
            self.snd_unknown.play()

    def controls_status(self) -> str:
        parts = [f"{type(p).__name__}: {p.status}" for p in self.panels]
        return "; ".join(parts + self.panel_notes)

    def handle_buttons(self):
        while True:
            try:
                name = self.presses.get_nowait()
            except queue.Empty:
                break
            self.handle_button(name)
        states = led_states(self.state == "reading", self.playback.paused,
                            self.finished_at is not None)
        for panel in self.panels:
            panel.show(states, self.book, self.page, self.volume_level)

    def handle_button(self, name: str):
        print(f"[button] {name}", flush=True)
        if self.in_panel:
            return
        if name in ("louder", "quieter"):
            self.step_volume(1 if name == "louder" else -1)
        elif self.state == "reading":
            self._reading_key(BUTTON_KEYS[name])
        elif not self.headless:  # the shelf is not visible headless
            self._shelf_key(BUTTON_KEYS[name])

    def step_volume(self, step: int):
        """One step of VOLUME_DB louder or quieter, stopping at either end.
        While no book plays, a tone at the new volume lets the child hear it."""
        level = max(0, min(len(VOLUME_DB) - 1, self.volume_level + step))
        if level == self.volume_level:
            return
        self.volume_level = level
        gain = volume_gain(self.volume_level)
        self.playback.set_gain(gain)
        print(f"[volume] {VOLUME_DB[self.volume_level]:+.0f} dB", flush=True)
        playing = (self.state == "reading" and not self.playback.paused
                   and self.finished_at is None)
        if not self.audio_ok or playing or self.playback.muted:
            return
        snd = self._volume_tones.get(self.volume_level)
        if snd is None:
            rate = pygame.mixer.get_init()[0]
            snd = pygame.mixer.Sound(buffer=tone((VOLUME_PITCHES[self.volume_level],), 0.15, rate))
            self._volume_tones[self.volume_level] = snd
        snd.set_volume(gain)
        snd.play()

    def handle_event(self, event):
        now = time.monotonic()
        if self.in_panel:
            self._handle_panel_event(event)
            return

        if event.type == pygame.KEYDOWN:
            self._feed_supervisor_buffer(event.unicode)
            if self.state == "shelf":
                self._shelf_key(event.key)
            else:
                self._reading_key(event.key)
            return

        if event.type in (pygame.MOUSEBUTTONDOWN, pygame.FINGERDOWN):
            if event.type == pygame.FINGERDOWN:
                x, y = event.x * self.size[0], event.y * self.size[1]
            else:
                x, y = event.pos
            if x < self.CORNER_SIZE and y < self.CORNER_SIZE:
                self.corner_held_since = now
                return
            third = max(0, min(2, int(3 * x / self.size[0])))
            if self.state == "shelf":
                self._shelf_key((pygame.K_LEFT, pygame.K_RETURN, pygame.K_RIGHT)[third])
            else:
                self._reading_key((pygame.K_LEFT, pygame.K_SPACE, pygame.K_RIGHT)[third])
        elif event.type in (pygame.MOUSEBUTTONUP, pygame.FINGERUP):
            self.corner_held_since = None
        elif event.type == pygame.MOUSEMOTION and self.corner_held_since is not None:
            if event.pos[0] >= self.CORNER_SIZE or event.pos[1] >= self.CORNER_SIZE:
                self.corner_held_since = None

    def _shelf_key(self, key):
        if not self.books:
            return
        if key in (pygame.K_LEFT, pygame.K_UP):
            self.shelf_idx = (self.shelf_idx - 1) % len(self.books)
        elif key in (pygame.K_RIGHT, pygame.K_DOWN):
            self.shelf_idx = (self.shelf_idx + 1) % len(self.books)
        elif key in (pygame.K_RETURN, pygame.K_KP_ENTER, pygame.K_SPACE):
            self.open_book(self.books[self.shelf_idx], paused=False)

    def _reading_key(self, key):
        if key in (pygame.K_SPACE, pygame.K_RETURN, pygame.K_KP_ENTER):
            if self.finished_at is None:
                self.playback.toggle_pause()
        elif key == pygame.K_RIGHT:
            if self.book.page_count == 1:
                self.skip(SKIP_SECS)
            elif self.page + 1 < self.book.page_count:
                self.goto_page(self.page + 1)
        elif key == pygame.K_LEFT:
            if self.book.page_count == 1:
                self.skip(-SKIP_SECS)
            else:
                self.previous_page()
        elif key in (pygame.K_BACKSPACE, pygame.K_HOME):
            self.close_book()

    def _feed_supervisor_buffer(self, ch: str):
        word = self.SUPERVISOR_WORD
        self.supervisor_buffer = (self.supervisor_buffer + (ch or "").lower())[-len(word):]
        if self.supervisor_buffer == word:
            self.supervisor_buffer = ""
            self.open_panel()

    def open_panel(self):
        self.in_panel = True
        self.corner_held_since = None
        pygame.mouse.set_visible(True)

    def close_panel(self):
        self.in_panel = False
        pygame.mouse.set_visible(False)

    def _handle_panel_event(self, event):
        if event.type != pygame.KEYDOWN:
            return
        if event.key == pygame.K_ESCAPE:
            self.close_panel()
        elif event.key == pygame.K_q:
            self.running = False
        elif event.key == pygame.K_m:
            self.playback.set_muted(not self.playback.muted)
        elif event.key == pygame.K_f:
            self.fullscreen = not self.fullscreen
            try:
                self.window.set_fullscreen(self.fullscreen)
            except (AttributeError, pygame.error):
                pass
        elif event.key == pygame.K_r:
            self.rescan()

    # ------------------------------------------------------------ loop

    def run(self):
        clock = pygame.time.Clock()
        while self.running:
            clock.tick(30)
            for event in pygame.event.get():
                if event.type != pygame.QUIT:  # only the supervisor gate quits
                    self.handle_event(event)
            self.handle_tags()
            self.handle_buttons()
            if (self.corner_held_since is not None and
                    time.monotonic() - self.corner_held_since >= self.CORNER_HOLD_SECONDS):
                self.open_panel()
            if self.state == "reading":
                self.tick_reading()
            elif time.monotonic() - self._rescanned_at >= self.RESCAN_SECONDS:
                self.rescan()
            if self.renderer is not None:
                self.draw()
                self.renderer.present()
        self.save_bookmark()
        self.playback.stop()
        for panel in self.panels:
            panel.close()

    # ------------------------------------------------------------ draw

    def draw(self):
        r = self.renderer
        r.draw_color = (*BG, 255)
        r.clear()
        if self.state == "shelf":
            self._draw_shelf()
        else:
            self._draw_reading()
        self._draw_corner_indicator()
        if self.in_panel:
            self._draw_panel()

    def _blit(self, entry, cx, cy, scale=1.0, alpha=255):
        tex, w, h = entry
        w, h = int(w * scale), int(h * scale)
        tex.alpha = alpha
        tex.draw(dstrect=(int(cx - w / 2), int(cy - h / 2), w, h))

    def _draw_shelf(self):
        w, h = self.size
        if not self.books:
            self._blit(self.text_texture("No books found", self.font_title), w / 2, h * 0.42)
            self._blit(self.text_texture("Insert the READALONG USB stick", self.font_panel, DIM),
                       w / 2, h * 0.55)
            return
        n = len(self.books)
        big = (int(w * 0.5), int(h * 0.66))
        small = (int(w * 0.3), int(h * 0.42))
        for offset in (-2, 2, -1, 1, 0):
            if abs(offset) * 2 >= n + (offset > 0):
                continue  # too few books to fill this slot without repeats
            book = self.books[(self.shelf_idx + offset) % n]
            entry = self.cover_texture(book, big if offset == 0 else small)
            cx = w / 2 + offset * w * 0.27
            self._blit(entry, cx, h * 0.42, alpha=255 if offset == 0 else 110)
        title = self.books[self.shelf_idx].title
        self._blit(self.text_texture(title, self.font_title), w / 2, h * 0.86)

    def _draw_reading(self):
        w, h = self.size
        fade = min(1.0, (time.monotonic() - self.turned_at) / self.TURN_SECONDS)
        if self.book.audiobook:
            self._draw_audiobook()
        elif self.book.pages:
            if self._prev_page_tex and fade < 1.0:
                self._blit(self._prev_page_tex, w / 2, h / 2, alpha=int(255 * (1 - fade)))
            if self._page_tex:
                self._blit(self._page_tex, w / 2, h / 2, alpha=int(255 * fade))
        else:
            cover = self.cover_texture(self.book, (int(w * 0.45), int(h * 0.8)))
            self._blit(cover, w * 0.3, h / 2)
            pulse = 1.0 + 0.3 * (1.0 - fade)
            number = self.text_texture(str(self.page + 1), self.font_page, ACCENT)
            self._blit(number, w * 0.75, h * 0.45, scale=pulse)
            total = self.text_texture(f"/ {self.book.page_count}", self.font_small, DIM)
            self._blit(total, w * 0.75, h * 0.68)
        if self.playback.paused:
            self._draw_play_invite()

    def _draw_audiobook(self):
        """The cover, and under it how far the recording has played, with
        a notch per chapter, when the book gives its duration."""
        w, h = self.size
        cover = self.cover_texture(self.book, (int(w * 0.7), int(h * 0.75)))
        self._blit(cover, w / 2, h * 0.44)
        if not self.book.duration:
            return
        done = max(0.0, min(1.0, self.playback.position() / self.book.duration))
        bw, bh = int(w * 0.5), max(4, int(h * 0.018))
        x, y = int((w - bw) / 2), int(h * 0.9)
        r = self.renderer
        r.draw_color = (*DIM, 255)
        r.fill_rect((x, y, bw, bh))
        r.draw_color = (*ACCENT, 255)
        r.fill_rect((x, y, int(bw * done), bh))
        # A notch where each chapter starts.
        r.draw_color = (*BG, 255)
        for t in self.book.turns:
            r.fill_rect((x + int(bw * t / self.book.duration) - 1, y, 2, bh))

    def _draw_play_invite(self):
        """Dims the page under a play symbol that breathes with the deck's
        cover key, while the book waits for a press of play."""
        w, h = self.size
        r = self.renderer
        r.draw_blend_mode = pygame.BLENDMODE_BLEND
        r.draw_color = (0, 0, 0, 120)
        r.fill_rect((0, 0, w, h))
        r.draw_blend_mode = pygame.BLENDMODE_NONE
        if self._invite_tex is None:
            img = deck_key_image("play", ICON_COLORS["play"], int(h * 0.3)) if Image else None
            if img is None:
                return
            surf = pygame.image.frombytes(img.tobytes(), img.size, "RGB")
            surf.set_colorkey((0, 0, 0))
            self._invite_tex = (Texture.from_surface(r, surf), *img.size)
        glow = deck_pulse(time.monotonic())
        self._blit(self._invite_tex, w / 2, h / 2, scale=1.0 + 0.08 * glow)

    def _draw_corner_indicator(self):
        if self.corner_held_since is None:
            return
        frac = min(1.0, (time.monotonic() - self.corner_held_since) / self.CORNER_HOLD_SECONDS)
        self.renderer.draw_color = (255, 255, 255, 200)
        self.renderer.fill_rect((10, 10, int((self.CORNER_SIZE - 20) * frac) + 1, 8))

    def _rfid_line(self) -> str:
        if self.tag_reader is None:
            return f"RFID:    {self.rfid_status}"
        return f"RFID:    {self.tag_reader.status}"

    def _draw_panel(self):
        w, h = self.size
        self.renderer.draw_color = (0, 0, 0, 200)
        self.renderer.fill_rect((0, 0, w, h))
        last = self.tag_reader.last_uid if self.tag_reader else None
        if last:
            book = book_for_tag(self.books, last)
            last_line = f"Last tag: {last}  ({book.title if book else 'unknown'})"
        else:
            last_line = "Last tag: none"
        lines = [
            f"Supervisor panel   v{__version__}",
            "",
            f"Books:   {len(self.books)}   [r] rescan",
            *[f"  ! {e[:70]}" for e in self.errors[:4]],
            *([f"  ! ... {len(self.errors) - 4} more"] if len(self.errors) > 4 else []),
            self._rfid_line(),
            last_line,
            f"Controls: {self.controls_status()[:70]}",
            f"Sound:   {'muted' if self.playback.muted else 'on'}"
            f", volume {VOLUME_DB[self.volume_level]:+.0f} dB   [m]",
            f"Window:  {'fullscreen' if self.fullscreen else 'windowed'}   [f]",
            "",
            "[esc] resume      [q] quit",
        ]
        if lines != self._panel_key:
            self._panel_key = lines
            self._panel_entries = [
                self.text_texture(line, self.font_panel, FG if i == 0 else DIM)
                if line else None for i, line in enumerate(lines)]
        y = h * 0.12
        step = self.font_panel.get_linesize() * 1.25
        for entry in self._panel_entries:
            if entry is not None:
                self._blit(entry, w / 2, y)
            y += step


def main():
    import traceback
    try:
        Readalongbox().run()
        return 0
    except KeyboardInterrupt:
        return 0
    except BaseException:
        # On the kiosk this lands in ~/readalongbox.log, which .bash_profile
        # shows on tty1 after X exits.
        traceback.print_exc()
        time.sleep(5)
        return 1
    finally:
        pygame.quit()


if __name__ == "__main__":
    sys.exit(main())
