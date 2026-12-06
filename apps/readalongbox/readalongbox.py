# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: BSD-3-Clause

"""Readalongbox: a fullscreen player for read-along books digitized from tape.

A book is one recorded tape side plus the times of its page-turn chimes,
optionally with scans of the pages. The shelf shows the covers; choosing a
book, or placing its RFID tag on the reader, plays the recording. With
scans, the page on screen turns at each chime. Without them, the cover is
shown with a page counter that advances at each chime, for reading along
in the printed book. Books are read from a USB stick, see books_roots().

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
    from PIL import Image, ImageDraw, ImageFont, ImageOps  # noqa: E402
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

    turns = data.get("turns", [])
    if not isinstance(turns, list) or not all(
            isinstance(t, (int, float)) and not isinstance(t, bool) for t in turns):
        raise BookError("turns must be a list of seconds")
    turns = tuple(float(t) for t in turns)
    if not all(math.isfinite(t) for t in turns):
        raise BookError("turns must be finite")
    if any(t <= 0 for t in turns) or any(b <= a for a, b in zip(turns, turns[1:], strict=False)):
        raise BookError("turns must be positive and increasing")

    cover = None
    if "cover" in data:
        cover = _book_file(directory, data["cover"], "cover", IMAGE_EXTS)

    pages = data.get("pages", [])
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

    return Book(directory, title.strip(), audio, turns, cover, pages, tags)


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


class TagReader(threading.Thread):
    """Poll the first PC/SC reader and queue the UID of each tag as it is
    placed. A tag left on the reader is queued once."""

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
        if not found:
            self.status = "no reader"
            return None
        reader = found[0]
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

    def show(self, states: dict[str, str], book: Book | None = None, page: int = 0):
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


# Stream Deck Mini keys, numbered from the top left, row by row. The
# controls sit on the bottom row, nearest the child.
DECK_KEYS = {0: "cover", 1: "page", 2: "stop", 3: "prev", 4: "play", 5: "next"}
DECK_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
ICON_COLORS = {"play": (80, 200, 120), "prev": (90, 160, 255),
               "next": (90, 160, 255), "stop": (240, 90, 90)}
ICON_OFF = (60, 60, 70)


def draw_icon(icon: str, color: tuple, size: int):
    """A PIL image of the "play", "pause", "prev", "next" or "stop" symbol."""
    img = Image.new("RGB", (size, size), "black")
    d = ImageDraw.Draw(img)

    def pts(*xy):
        return [(x * size, y * size) for x, y in xy]

    if icon == "play":
        d.polygon(pts((0.32, 0.22), (0.32, 0.78), (0.78, 0.5)), fill=color)
    elif icon == "pause":
        d.rectangle(pts((0.28, 0.24), (0.43, 0.76)), fill=color)
        d.rectangle(pts((0.57, 0.24), (0.72, 0.76)), fill=color)
    elif icon == "prev":
        d.rectangle(pts((0.22, 0.24), (0.32, 0.76)), fill=color)
        d.polygon(pts((0.78, 0.24), (0.78, 0.76), (0.36, 0.5)), fill=color)
    elif icon == "next":
        d.rectangle(pts((0.68, 0.24), (0.78, 0.76)), fill=color)
        d.polygon(pts((0.22, 0.24), (0.22, 0.76), (0.64, 0.5)), fill=color)
    elif icon == "stop":
        d.rectangle(pts((0.27, 0.27), (0.73, 0.73)), fill=color)
    return img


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
    """A Stream Deck as the control panel: four control keys, the cover and
    the page number. Key presses arrive on the library's reader thread and
    are queued for the main loop. A deck plugged in later is found within
    RETRY_SECONDS; one unplugged is dropped and looked for again."""

    RETRY_SECONDS = 5.0
    BRIGHTNESS = 60

    def __init__(self, presses: queue.Queue, transport: str | None = None):
        self.presses = presses
        self.transport = transport
        self.deck = None
        self.status = "no deck"
        self._shown: dict[int, tuple] = {}
        self._tried_at = 0.0
        self._connect()

    def _connect(self):
        self._tried_at = time.monotonic()
        try:
            decks = DeviceManager(self.transport).enumerate()
        except Exception as e:  # no hidapi backend
            self.status = f"unavailable ({type(e).__name__}: {e})"
            return
        decks = [d for d in decks if d.is_visual() and d.key_count() >= len(DECK_KEYS)]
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
        self.status = deck.deck_type()
        print(f"[deck] {self.status}", flush=True)

    def _on_key(self, _deck, key: int, pressed: bool):
        name = DECK_KEYS.get(key)
        if pressed and name in BUTTONS:
            self.presses.put(name)

    def show(self, states: dict[str, str], book: Book | None = None, page: int = 0):
        if self.deck is None:
            if time.monotonic() - self._tried_at >= self.RETRY_SECONDS:
                self._connect()
            if self.deck is None:
                return
        if not self.deck.connected():
            self.close()
            return
        blink_on = int(time.monotonic() * 2) % 2 == 0
        for key, name in DECK_KEYS.items():
            if name == "cover":
                want = (name, book.cover if book else None)
            elif name == "page":
                want = (name, (page + 1, book.page_count) if book else None)
            else:
                want = (name, *deck_icon(name, states[name], blink_on))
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

    def _render(self, want: tuple):
        size = self.deck.key_image_format()["size"][0]
        name, *rest = want
        if name == "cover":
            if rest[0] is not None:
                try:
                    return PILHelper.create_scaled_image(self.deck, Image.open(rest[0]))
                except Exception as e:  # Pillow raises more than OSError
                    print(f"[deck] {rest[0]}: {e}", flush=True)
            return PILHelper.create_image(self.deck)
        if name == "page":
            img = PILHelper.create_image(self.deck)
            if rest[0] is not None:
                draw = ImageDraw.Draw(img)
                _draw_centered(draw, (size / 2, size * 0.42), str(rest[0][0]),
                               _deck_font(size // 3), ACCENT)
                _draw_centered(draw, (size / 2, size * 0.78), f"/ {rest[0][1]}",
                               _deck_font(size // 5), DIM)
            return img
        icon, color = rest
        return draw_icon(icon, color, size)

    def close(self):
        if self.deck is not None:
            try:
                self.deck.reset()
                self.deck.close()
            except Exception:
                pass
        self.deck = None
        self.status = "no deck"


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

    def show(self, states: dict[str, str], book: Book | None = None, page: int = 0):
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
        self.paused = False
        self.end_after: float | None = None
        self._offset = 0.0
        self._wall_start = 0.0

    def start(self, book: Book, at: float = 0.0):
        self.paused = False
        self._offset = max(0.0, at)
        self.end_after = None
        if self.audio_ok:
            try:
                pygame.mixer.music.load(str(book.audio))
                pygame.mixer.music.set_volume(0.0 if self.muted else 1.0)
                pygame.mixer.music.play(start=self._offset)
                return
            except pygame.error as e:
                print(f"[play] {book.audio}: {e}", flush=True)
        # No sound: let the pages run on the clock and end a while after
        # the last turn.
        self._wall_start = time.monotonic()
        self.end_after = (book.turns[-1] if book.turns else 0.0) + 20.0

    def seek(self, book: Book, at: float):
        self.start(book, at)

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
        if self.audio_ok:
            pygame.mixer.music.set_volume(0.0 if muted else 1.0)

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

    def open_book(self, book: Book):
        print(f"[play] {book.title} ({book.path})", flush=True)
        self.book = book
        self.state = "reading"
        self.finished_at = None
        self.page = 0
        self._prev_page_tex = None
        self._page_tex = self._load_page(0)
        self.turned_at = time.monotonic()
        self.playback.start(book)

    def close_book(self):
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

    def previous_page(self):
        into = self.playback.position() - page_start(self.book.turns, self.page)
        self.goto_page(self.page if into > 2.0 else self.page - 1)

    def tick_reading(self):
        now = time.monotonic()
        if self.finished_at is None and self.playback.finished():
            self.finished_at = now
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
            panel.show(states, self.book, self.page)

    def handle_button(self, name: str):
        print(f"[button] {name}", flush=True)
        if self.in_panel:
            return
        if self.state == "reading":
            self._reading_key(BUTTON_KEYS[name])
        elif not self.headless:  # the shelf is not visible headless
            self._shelf_key(BUTTON_KEYS[name])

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
            self.open_book(self.books[self.shelf_idx])

    def _reading_key(self, key):
        if key in (pygame.K_SPACE, pygame.K_RETURN, pygame.K_KP_ENTER):
            if self.finished_at is None:
                self.playback.toggle_pause()
        elif key == pygame.K_RIGHT:
            if self.page + 1 < self.book.page_count:
                self.goto_page(self.page + 1)
        elif key == pygame.K_LEFT:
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
        if self.book.pages:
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
            self._draw_pause_symbol()

    def _draw_pause_symbol(self):
        w, h = self.size
        r = self.renderer
        r.draw_color = (0, 0, 0, 140)
        r.fill_rect((0, 0, w, h))
        bar_w, bar_h = int(h * 0.06), int(h * 0.25)
        r.draw_color = (*FG, 255)
        for dx in (-1.4, 0.4):
            r.fill_rect((int(w / 2 + dx * bar_w), int(h / 2 - bar_h / 2), bar_w, bar_h))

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
            f"Sound:   {'muted' if self.playback.muted else 'on'}   [m]",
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
