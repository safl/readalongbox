# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: BSD-3-Clause

"""Smashbox — a fullscreen, toddler-safe keyboard smash toy.

Inspired by the toy at tinyfingers.net. Press any key, click
anywhere, or touch the screen and something colorful happens. Designed
to run on a Raspberry Pi in kiosk mode (X11 on tty1).

Supervisor gate to exit:
    * hold the top-left corner for ~2 seconds, OR
    * type the cheat code "iddqd".
Inside the supervisor panel:
    [t] cycle theme, [m] mute/unmute, [f] toggle fullscreen,
    [g] cycle mode (smash → counting → alphabet → counting to 30 →
        whack-a-mole),
    [r] reset counter, [q] quit, [esc] resume.

With a PaPiRus e-ink HAT fitted, its buttons cycle the game and the theme
and turn the volume down and up, and its panel shows the game, theme,
volume and IP address; see PAPIRUS_BUTTONS. Ctrl+G and Ctrl+T cycle the
game and the theme from the keyboard, and Ctrl+<n> and Shift+<n> pick the
n-th game and theme.
"""

from __future__ import annotations

# Bumped manually before tagging a release. The GitHub Actions
# release workflow also sed-overrides this line with the pushed tag
# at build time, so tagged images always report the tag — but for
# `pip install`-ish use the literal here is the source of truth.
__version__ = "0.5.1"

import sys

# `--version` is the only CLI arg we handle without pygame — answered
# here, before the SDL imports below, so ops scripts (and a quick
# `smashbox.py --version` over ssh from the kiosk) work even when
# pygame isn't installed in the active interpreter.
if any(a in ("--version", "-V") for a in sys.argv[1:]):
    print(f"smashbox {__version__}")
    sys.exit(0)

import fcntl
import itertools
import math
import os
import queue
import random
import signal
import socket
import subprocess
import struct
import threading
import time
from pathlib import Path

# Prefer the KMS/DRM video driver when no display server is present (the
# Raspberry Pi kiosk case). Fall back to whatever pygame picks otherwise.
if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
    os.environ.setdefault("SDL_VIDEODRIVER", "kmsdrm")
os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")

# On the Raspberry Pi (Pi OS Lite has no Pulse/Pipewire installed),
# tell SDL to go straight to ALSA. Otherwise it probes pulse → pipewire
# → alsa, eating ~30-150ms at init on each failed probe AND occasionally
# falling back to the dummy driver if a half-installed pulse confuses it.
# Detected via /proc/device-tree/model so this is a no-op on dev hosts
# where pulse/pipewire actually exist and should keep handling routing.
try:
    with open("/proc/device-tree/model", "rb") as _f:
        if b"Raspberry Pi" in _f.read():
            os.environ.setdefault("SDL_AUDIODRIVER", "alsa")
except OSError:
    pass

import numpy as np  # noqa: E402  -- used for synthesized audio
import pygame  # noqa: E402
from pygame._sdl2.video import Window, Renderer, Texture  # noqa: E402
try:
    from pygame._sdl2.audio import get_audio_device_names  # noqa: E402
except ImportError:
    get_audio_device_names = None  # type: ignore[assignment]

try:
    import gpiozero  # noqa: E402
except ImportError:
    gpiozero = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Themes
# ---------------------------------------------------------------------------

THEMES = {
    "space": {
        "bg_top": (8, 6, 32),
        "bg_bottom": (32, 12, 72),
        "palette": [
            (255, 245, 200), (255, 200, 120), (180, 200, 255),
            (255, 120, 200), (160, 255, 240), (255, 255, 255),
        ],
        "shapes": ("star",),
        "ambient": "stars",
    },
    "underwater": {
        "bg_top": (4, 40, 80),
        "bg_bottom": (8, 90, 140),
        "palette": [
            (255, 200, 80), (255, 130, 100), (140, 230, 255),
            (180, 255, 200), (255, 180, 220), (90, 200, 230),
        ],
        "shapes": ("fish", "bubble"),
        "ambient": "sea",
    },
    "confetti": {
        "bg_top": (20, 20, 30),
        "bg_bottom": (60, 30, 90),
        "palette": [
            (255, 80, 110), (255, 200, 60), (90, 220, 130),
            (90, 180, 255), (220, 120, 255), (255, 255, 255),
        ],
        "shapes": ("rect",),
        "ambient": "none",
    },
    # Two themes that also bring characters to the target games; see
    # THEME_CAST.
    "pups": {
        "bg_top": (140, 200, 245),
        "bg_bottom": (110, 185, 95),
        "palette": [
            (230, 60, 50), (255, 200, 40), (60, 140, 230),
            (255, 140, 40), (255, 255, 255), (150, 90, 50),
        ],
        "shapes": ("bone",),
        "ambient": "none",
    },
    "farm": {
        "bg_top": (175, 215, 245),
        "bg_bottom": (160, 130, 80),
        "palette": [
            (245, 170, 190), (130, 90, 55), (255, 220, 120),
            (120, 190, 90), (255, 255, 255), (200, 120, 145),
        ],
        "shapes": ("blob",),
        "ambient": "none",
    },
}
THEME_ORDER = ["confetti", "space", "underwater", "pups", "farm"]
# The particle shapes each ambient style spawns; "sea" mixes swimming fish
# and rising bubbles.
AMBIENT_SHAPES = {"none": (), "stars": ("star",), "sea": ("fish", "bubble")}


# ---------------------------------------------------------------------------
# Clip-art: small drawn-from-primitives sprites that float alongside the
# pressed letter. Pygame primitives only, so this scales to 4K, ships zero
# assets, and has no font/emoji dependency.
# ---------------------------------------------------------------------------

def _clip_sun(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    cx = cy = size / 2
    r = size * 0.28
    rw = max(2, size // 25)
    for i in range(8):
        a = i * math.pi / 4
        p1 = (cx + math.cos(a) * r * 1.35, cy + math.sin(a) * r * 1.35)
        p2 = (cx + math.cos(a) * r * 1.80, cy + math.sin(a) * r * 1.80)
        pygame.draw.line(s, (255, 140, 30), p1, p2, rw)
    pygame.draw.circle(s, (255, 220, 50), (int(cx), int(cy)), int(r))
    er = max(2, size // 50)
    pygame.draw.circle(s, (60, 40, 0),
                       (int(cx - r * 0.3), int(cy - r * 0.15)), er)
    pygame.draw.circle(s, (60, 40, 0),
                       (int(cx + r * 0.3), int(cy - r * 0.15)), er)
    pygame.draw.arc(s, (60, 40, 0),
                    pygame.Rect(int(cx - r * 0.4), int(cy - r * 0.1),
                                int(r * 0.8), int(r * 0.6)),
                    math.pi + 0.3, 2 * math.pi - 0.3, max(2, size // 50))
    return s


def _clip_heart(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    cx, cy = size / 2, size / 2
    sc = size * 0.4 / 16
    pts = []
    for i in range(48):
        t = (i / 48) * math.tau
        x = 16 * math.sin(t) ** 3
        y = -(13 * math.cos(t) - 5 * math.cos(2 * t)
              - 2 * math.cos(3 * t) - math.cos(4 * t))
        pts.append((cx + x * sc, cy + y * sc - size * 0.05))
    pygame.draw.polygon(s, (240, 70, 100), pts)
    hl = [(p[0] - size * 0.04, p[1] - size * 0.09) for p in pts[2:9]]
    pygame.draw.polygon(s, (255, 180, 200), hl)
    return s


def _clip_star(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    cx = cy = size / 2
    R, r = size * 0.45, size * 0.18
    pts = []
    for i in range(10):
        a = i * math.pi / 5 - math.pi / 2
        rr = R if i % 2 == 0 else r
        pts.append((cx + math.cos(a) * rr, cy + math.sin(a) * rr))
    pygame.draw.polygon(s, (255, 215, 60), pts)
    pygame.draw.polygon(s, (200, 150, 30), pts, max(2, size // 40))
    return s


def _clip_cloud(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    by = size * 0.62
    pygame.draw.ellipse(s, (200, 210, 235),
                        pygame.Rect(size * 0.1, by - size * 0.04,
                                    size * 0.8, size * 0.24))
    for cx, dy, rr in [(0.30, 0.0, 0.20), (0.50, -0.10, 0.25), (0.70, 0.0, 0.18)]:
        pygame.draw.circle(s, (245, 245, 255),
                           (int(size * cx), int(by + size * dy)),
                           int(size * rr))
    pygame.draw.rect(s, (245, 245, 255),
                     pygame.Rect(int(size * 0.25), int(by),
                                 int(size * 0.5), int(size * 0.22)))
    return s


def _clip_flower(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    cx = cy = size / 2
    for i in range(6):
        a = i * math.tau / 6
        pygame.draw.circle(s, (255, 130, 200),
                           (int(cx + math.cos(a) * size * 0.22),
                            int(cy + math.sin(a) * size * 0.22)),
                           int(size * 0.18))
    pygame.draw.circle(s, (255, 220, 80), (int(cx), int(cy)), int(size * 0.12))
    return s


def _clip_lightning(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    pts = [
        (size * 0.55, size * 0.05), (size * 0.25, size * 0.50),
        (size * 0.45, size * 0.50), (size * 0.30, size * 0.95),
        (size * 0.75, size * 0.40), (size * 0.55, size * 0.40),
        (size * 0.70, size * 0.05),
    ]
    pygame.draw.polygon(s, (255, 220, 30), pts)
    pygame.draw.polygon(s, (200, 140, 0), pts, max(2, size // 40))
    return s


def _clip_balloon(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    color = random.choice([(255, 100, 100), (100, 200, 255),
                           (200, 120, 255), (100, 220, 130),
                           (255, 180, 80)])
    pygame.draw.ellipse(s, color,
                        pygame.Rect(size * 0.2, size * 0.05,
                                    size * 0.6, size * 0.7))
    hl = pygame.Surface((int(size * 0.18), int(size * 0.20)),
                        pygame.SRCALPHA)
    pygame.draw.ellipse(hl, (255, 255, 255, 160), hl.get_rect())
    s.blit(hl, (int(size * 0.30), int(size * 0.15)))
    pygame.draw.polygon(s, color, [
        (size * 0.50, size * 0.72),
        (size * 0.42, size * 0.80),
        (size * 0.58, size * 0.80),
    ])
    pygame.draw.line(s, (90, 90, 90),
                     (size * 0.50, size * 0.80),
                     (size * 0.42, size * 0.97),
                     max(1, size // 80))
    return s


def _clip_snowflake(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    cx = cy = size / 2
    arm = size * 0.42
    aw = max(2, size // 30)
    color = (200, 230, 255)
    for i in range(6):
        a = i * math.tau / 6
        ex = cx + math.cos(a) * arm
        ey = cy + math.sin(a) * arm
        pygame.draw.line(s, color, (cx, cy), (ex, ey), aw)
        for bp in (0.55, 0.80):
            bx = cx + math.cos(a) * arm * bp
            by = cy + math.sin(a) * arm * bp
            bl = arm * 0.18
            for j in (-1, 1):
                ba = a + j * math.pi / 3
                pygame.draw.line(s, color, (bx, by),
                                 (bx + math.cos(ba) * bl,
                                  by + math.sin(ba) * bl), aw)
    pygame.draw.circle(s, (240, 250, 255),
                       (int(cx), int(cy)), int(size * 0.08))
    return s


def _clip_music_note(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    c = (50, 60, 90)
    pygame.draw.ellipse(s, c,
                        pygame.Rect(size * 0.2, size * 0.60,
                                    size * 0.30, size * 0.25))
    pygame.draw.rect(s, c,
                     pygame.Rect(size * 0.48, size * 0.15,
                                 size * 0.06, size * 0.55))
    pygame.draw.polygon(s, c, [
        (size * 0.54, size * 0.15),
        (size * 0.85, size * 0.30),
        (size * 0.75, size * 0.55),
        (size * 0.54, size * 0.40),
    ])
    return s


def _clip_apple(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    pygame.draw.ellipse(s, (220, 50, 50),
                        pygame.Rect(size * 0.15, size * 0.25,
                                    size * 0.7, size * 0.7))
    hl = pygame.Surface((int(size * 0.17), int(size * 0.20)),
                        pygame.SRCALPHA)
    pygame.draw.ellipse(hl, (255, 200, 200, 200), hl.get_rect())
    s.blit(hl, (int(size * 0.27), int(size * 0.32)))
    pygame.draw.rect(s, (90, 60, 30),
                     pygame.Rect(size * 0.48, size * 0.12,
                                 size * 0.06, size * 0.18))
    pygame.draw.polygon(s, (90, 180, 60), [
        (size * 0.52, size * 0.20),
        (size * 0.72, size * 0.15),
        (size * 0.62, size * 0.30),
    ])
    return s


def _clip_bell(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    cx = size / 2
    body = (255, 200, 50)
    edge = (180, 130, 20)
    # Flared trapezoid body.
    trap = [
        (cx - size * 0.22, size * 0.30),
        (cx + size * 0.22, size * 0.30),
        (cx + size * 0.38, size * 0.74),
        (cx - size * 0.38, size * 0.74),
    ]
    pygame.draw.polygon(s, body, trap)
    pygame.draw.polygon(s, edge, trap, max(2, size // 50))
    # Rounded dome on top of the trapezoid.
    pygame.draw.circle(s, body, (int(cx), int(size * 0.30)), int(size * 0.22))
    pygame.draw.circle(s, edge, (int(cx), int(size * 0.30)),
                       int(size * 0.22), max(2, size // 50))
    # Rim along the bottom (slightly darker).
    pygame.draw.ellipse(s, edge,
                        pygame.Rect(int(cx - size * 0.40), int(size * 0.70),
                                    int(size * 0.80), int(size * 0.10)),
                        width=max(2, size // 40))
    # Clapper.
    pygame.draw.circle(s, edge,
                       (int(cx), int(size * 0.82)), max(3, int(size * 0.05)))
    # Handle.
    pygame.draw.rect(s, body,
                     pygame.Rect(int(cx - size * 0.025), int(size * 0.07),
                                 int(size * 0.05), int(size * 0.07)))
    return s


def _clip_arrow(size):
    # Up-arrow by default; rotated at draw time for other directions.
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    fill = (255, 255, 255)
    edge = (60, 60, 70)
    pts = [
        (size * 0.50, size * 0.10),
        (size * 0.85, size * 0.45),
        (size * 0.65, size * 0.45),
        (size * 0.65, size * 0.90),
        (size * 0.35, size * 0.90),
        (size * 0.35, size * 0.45),
        (size * 0.15, size * 0.45),
    ]
    pygame.draw.polygon(s, fill, pts)
    pygame.draw.polygon(s, edge, pts, max(2, size // 40))
    return s


def _clip_dog(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    cx, cy = size / 2, size / 2
    body = (180, 130, 80)
    dark = (110, 70, 30)
    # Floppy ears (behind head).
    pygame.draw.ellipse(s, dark, pygame.Rect(
        int(cx - size * 0.40), int(cy - size * 0.25),
        int(size * 0.22), int(size * 0.34)))
    pygame.draw.ellipse(s, dark, pygame.Rect(
        int(cx + size * 0.18), int(cy - size * 0.25),
        int(size * 0.22), int(size * 0.34)))
    # Head.
    pygame.draw.ellipse(s, body, pygame.Rect(
        int(cx - size * 0.32), int(cy - size * 0.25),
        int(size * 0.64), int(size * 0.55)))
    # Lighter snout.
    pygame.draw.ellipse(s, (220, 180, 120), pygame.Rect(
        int(cx - size * 0.18), int(cy + size * 0.05),
        int(size * 0.36), int(size * 0.25)))
    # Eyes.
    eye_r = max(2, int(size * 0.04))
    pygame.draw.circle(s, (30, 20, 10),
                       (int(cx - size * 0.13), int(cy - size * 0.05)), eye_r)
    pygame.draw.circle(s, (30, 20, 10),
                       (int(cx + size * 0.13), int(cy - size * 0.05)), eye_r)
    # Nose + tongue.
    pygame.draw.ellipse(s, (30, 20, 10), pygame.Rect(
        int(cx - size * 0.06), int(cy + size * 0.08),
        int(size * 0.12), int(size * 0.08)))
    pygame.draw.ellipse(s, (240, 100, 130), pygame.Rect(
        int(cx - size * 0.05), int(cy + size * 0.22),
        int(size * 0.10), int(size * 0.08)))
    return s


def _clip_cat(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    cx, cy = size / 2, size / 2
    body = (140, 140, 145)
    inner = (240, 180, 190)
    # Pointed ears (outer + inner triangles).
    pygame.draw.polygon(s, body, [
        (cx - size * 0.32, cy - size * 0.05),
        (cx - size * 0.10, cy - size * 0.40),
        (cx - size * 0.05, cy - size * 0.10),
    ])
    pygame.draw.polygon(s, body, [
        (cx + size * 0.32, cy - size * 0.05),
        (cx + size * 0.10, cy - size * 0.40),
        (cx + size * 0.05, cy - size * 0.10),
    ])
    pygame.draw.polygon(s, inner, [
        (cx - size * 0.24, cy - size * 0.08),
        (cx - size * 0.13, cy - size * 0.30),
        (cx - size * 0.08, cy - size * 0.13),
    ])
    pygame.draw.polygon(s, inner, [
        (cx + size * 0.24, cy - size * 0.08),
        (cx + size * 0.13, cy - size * 0.30),
        (cx + size * 0.08, cy - size * 0.13),
    ])
    # Head.
    pygame.draw.ellipse(s, body, pygame.Rect(
        int(cx - size * 0.32), int(cy - size * 0.20),
        int(size * 0.64), int(size * 0.55)))
    # Green eyes with vertical pupils.
    pygame.draw.ellipse(s, (90, 200, 90), pygame.Rect(
        int(cx - size * 0.18), int(cy - size * 0.05),
        int(size * 0.10), int(size * 0.14)))
    pygame.draw.ellipse(s, (90, 200, 90), pygame.Rect(
        int(cx + size * 0.08), int(cy - size * 0.05),
        int(size * 0.10), int(size * 0.14)))
    slit = max(2, size // 50)
    pygame.draw.line(s, (20, 20, 20),
                     (cx - size * 0.13, cy - size * 0.04),
                     (cx - size * 0.13, cy + size * 0.08), slit)
    pygame.draw.line(s, (20, 20, 20),
                     (cx + size * 0.13, cy - size * 0.04),
                     (cx + size * 0.13, cy + size * 0.08), slit)
    # Nose + whiskers.
    pygame.draw.polygon(s, (220, 120, 140), [
        (cx, cy + size * 0.10),
        (cx - size * 0.05, cy + size * 0.16),
        (cx + size * 0.05, cy + size * 0.16),
    ])
    ww = max(1, size // 80)
    for dy in (-0.01, 0.01):
        for side in (-1, 1):
            pygame.draw.line(s, (40, 40, 40),
                             (cx + side * size * 0.06,
                              cy + size * 0.18 + size * dy),
                             (cx + side * size * 0.30,
                              cy + size * 0.18 + size * dy), ww)
    return s


def _clip_cow(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    cx, cy = size / 2, size / 2
    white = (250, 250, 250)
    black = (40, 40, 50)
    pink = (245, 190, 200)
    edge = max(2, size // 50)
    # Horns (small white ovals with outlines).
    for sx in (-0.42, 0.28):
        r = pygame.Rect(int(cx + size * sx), int(cy - size * 0.35),
                        int(size * 0.14), int(size * 0.10))
        pygame.draw.ellipse(s, white, r)
        pygame.draw.ellipse(s, black, r, edge)
    # Ears (white outer + pink inner).
    for sx in (-0.45, 0.27):
        pygame.draw.ellipse(s, white, pygame.Rect(
            int(cx + size * sx), int(cy - size * 0.20),
            int(size * 0.18), int(size * 0.20)))
        pygame.draw.ellipse(s, pink, pygame.Rect(
            int(cx + size * (sx + 0.04)), int(cy - size * 0.16),
            int(size * 0.10), int(size * 0.12)))
    # Head.
    pygame.draw.ellipse(s, white, pygame.Rect(
        int(cx - size * 0.30), int(cy - size * 0.25),
        int(size * 0.60), int(size * 0.65)))
    # Black patches on head — the iconic Friesian cow look.
    pygame.draw.ellipse(s, black, pygame.Rect(
        int(cx - size * 0.26), int(cy - size * 0.22),
        int(size * 0.16), int(size * 0.14)))
    pygame.draw.ellipse(s, black, pygame.Rect(
        int(cx + size * 0.10), int(cy - size * 0.18),
        int(size * 0.18), int(size * 0.12)))
    # Snout (large pink oval) + nostrils.
    pygame.draw.ellipse(s, pink, pygame.Rect(
        int(cx - size * 0.20), int(cy + size * 0.12),
        int(size * 0.40), int(size * 0.25)))
    for sx in (-0.10, 0.05):
        pygame.draw.ellipse(s, black, pygame.Rect(
            int(cx + size * sx), int(cy + size * 0.20),
            int(size * 0.05), int(size * 0.06)))
    # Eyes.
    eye_r = max(2, int(size * 0.04))
    pygame.draw.circle(s, black,
                       (int(cx - size * 0.13), int(cy - size * 0.05)), eye_r)
    pygame.draw.circle(s, black,
                       (int(cx + size * 0.13), int(cy - size * 0.05)), eye_r)
    return s


def _clip_owl(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    cx, cy = size / 2, size / 2
    body = (140, 100, 70)
    pale = (230, 200, 160)
    edge = max(2, size // 50)
    # Ear tufts.
    pygame.draw.polygon(s, body, [
        (cx - size * 0.25, cy - size * 0.15),
        (cx - size * 0.32, cy - size * 0.40),
        (cx - size * 0.15, cy - size * 0.25),
    ])
    pygame.draw.polygon(s, body, [
        (cx + size * 0.25, cy - size * 0.15),
        (cx + size * 0.32, cy - size * 0.40),
        (cx + size * 0.15, cy - size * 0.25),
    ])
    # Round body + lighter belly.
    pygame.draw.ellipse(s, body, pygame.Rect(
        int(cx - size * 0.35), int(cy - size * 0.25),
        int(size * 0.70), int(size * 0.75)))
    pygame.draw.ellipse(s, pale, pygame.Rect(
        int(cx - size * 0.22), int(cy + size * 0.00),
        int(size * 0.44), int(size * 0.42)))
    # Huge eye discs — the iconic owl feature.
    eye_r = int(size * 0.16)
    for sx in (-0.17, 0.17):
        cx_e = int(cx + size * sx)
        cy_e = int(cy - size * 0.05)
        pygame.draw.circle(s, (245, 245, 245), (cx_e, cy_e), eye_r)
        pygame.draw.circle(s, (20, 20, 20), (cx_e, cy_e), int(size * 0.08))
        pygame.draw.circle(s, body, (cx_e, cy_e), eye_r, edge)
    # Beak (yellow triangle).
    pygame.draw.polygon(s, (240, 180, 60), [
        (cx, cy + size * 0.10),
        (cx - size * 0.05, cy + size * 0.18),
        (cx + size * 0.05, cy + size * 0.18),
    ])
    return s


def _clip_bird(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    cx, cy = size / 2, size / 2
    body = (90, 170, 230)
    wing = (60, 130, 200)
    belly = (240, 240, 255)
    # Body + belly (side view, beak on the left).
    pygame.draw.ellipse(s, body, pygame.Rect(
        int(cx - size * 0.30), int(cy - size * 0.10),
        int(size * 0.55), int(size * 0.40)))
    pygame.draw.ellipse(s, belly, pygame.Rect(
        int(cx - size * 0.22), int(cy + size * 0.02),
        int(size * 0.30), int(size * 0.25)))
    # Head.
    pygame.draw.circle(s, body,
                       (int(cx - size * 0.18), int(cy - size * 0.12)),
                       int(size * 0.15))
    # Wing.
    pygame.draw.ellipse(s, wing, pygame.Rect(
        int(cx - size * 0.10), int(cy - size * 0.05),
        int(size * 0.30), int(size * 0.20)))
    # Orange beak (triangle pointing left).
    pygame.draw.polygon(s, (240, 160, 50), [
        (cx - size * 0.36, cy - size * 0.13),
        (cx - size * 0.18, cy - size * 0.18),
        (cx - size * 0.18, cy - size * 0.08),
    ])
    # Eye.
    pygame.draw.circle(s, (20, 20, 20),
                       (int(cx - size * 0.20), int(cy - size * 0.16)),
                       max(2, int(size * 0.025)))
    # Tail (triangle pointing right).
    pygame.draw.polygon(s, wing, [
        (cx + size * 0.25, cy + size * 0.05),
        (cx + size * 0.42, cy - size * 0.05),
        (cx + size * 0.42, cy + size * 0.18),
    ])
    # Leg (single line down).
    pygame.draw.line(s, (240, 160, 50),
                     (cx + size * 0.05, cy + size * 0.28),
                     (cx + size * 0.05, cy + size * 0.42),
                     max(2, size // 60))
    return s


def _clip_sheep(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    cx, cy = size / 2, size / 2
    wool = (245, 240, 235)
    face = (60, 50, 50)
    # Wool body — overlapping puffs.
    for fx, fy, fr in [
        (-0.18, 0.05, 0.18), (0.18, 0.05, 0.18),
        (-0.10, -0.10, 0.16), (0.10, -0.10, 0.16),
        (0.0, 0.18, 0.18), (-0.25, 0.20, 0.14), (0.25, 0.20, 0.14),
    ]:
        pygame.draw.circle(s, wool,
                           (int(cx + size * fx), int(cy + size * fy)),
                           int(size * fr))
    # Dark face (oval).
    pygame.draw.ellipse(s, face, pygame.Rect(
        int(cx - size * 0.14), int(cy - size * 0.32),
        int(size * 0.28), int(size * 0.28)))
    # Tuft of wool on forehead.
    pygame.draw.circle(s, wool,
                       (int(cx), int(cy - size * 0.32)),
                       int(size * 0.08))
    # Ears (small dark ovals at the sides of the face).
    for sx in (-0.18, 0.18):
        pygame.draw.ellipse(s, face, pygame.Rect(
            int(cx + size * sx - size * 0.05),
            int(cy - size * 0.22),
            int(size * 0.10), int(size * 0.08)))
    # Eyes.
    eye_r = max(2, int(size * 0.025))
    pygame.draw.circle(s, (245, 245, 245),
                       (int(cx - size * 0.05), int(cy - size * 0.22)), eye_r)
    pygame.draw.circle(s, (245, 245, 245),
                       (int(cx + size * 0.05), int(cy - size * 0.22)), eye_r)
    # Legs (two short dark rectangles).
    for sx in (-0.12, 0.12):
        pygame.draw.rect(s, face, pygame.Rect(
            int(cx + size * sx - size * 0.03), int(cy + size * 0.30),
            int(size * 0.06), int(size * 0.14)))
    return s


def _clip_pig(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    cx, cy = size / 2, size / 2
    body = (245, 170, 190)
    dark = (200, 130, 150)
    # Ears (triangles at top).
    pygame.draw.polygon(s, body, [
        (cx - size * 0.32, cy - size * 0.10),
        (cx - size * 0.22, cy - size * 0.32),
        (cx - size * 0.10, cy - size * 0.15),
    ])
    pygame.draw.polygon(s, body, [
        (cx + size * 0.32, cy - size * 0.10),
        (cx + size * 0.22, cy - size * 0.32),
        (cx + size * 0.10, cy - size * 0.15),
    ])
    # Head (round).
    pygame.draw.ellipse(s, body, pygame.Rect(
        int(cx - size * 0.30), int(cy - size * 0.20),
        int(size * 0.60), int(size * 0.60)))
    # Big snout disc.
    pygame.draw.ellipse(s, dark, pygame.Rect(
        int(cx - size * 0.18), int(cy + size * 0.10),
        int(size * 0.36), int(size * 0.22)))
    # Nostrils.
    for sx in (-0.07, 0.04):
        pygame.draw.ellipse(s, (60, 30, 40), pygame.Rect(
            int(cx + size * sx), int(cy + size * 0.18),
            int(size * 0.04), int(size * 0.07)))
    # Eyes.
    eye_r = max(2, int(size * 0.035))
    pygame.draw.circle(s, (30, 20, 20),
                       (int(cx - size * 0.13), int(cy - size * 0.03)), eye_r)
    pygame.draw.circle(s, (30, 20, 20),
                       (int(cx + size * 0.13), int(cy - size * 0.03)), eye_r)
    return s


def _clip_frog(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    cx, cy = size / 2, size / 2
    green = (110, 190, 90)
    dark = (70, 140, 60)
    # Body (wide ellipse).
    pygame.draw.ellipse(s, green, pygame.Rect(
        int(cx - size * 0.40), int(cy - size * 0.05),
        int(size * 0.80), int(size * 0.55)))
    # Lighter underbelly.
    pygame.draw.ellipse(s, (200, 230, 170), pygame.Rect(
        int(cx - size * 0.25), int(cy + size * 0.20),
        int(size * 0.50), int(size * 0.25)))
    # Eye bulges on top — the iconic frog look.
    eye_r = size * 0.13
    for sx in (-0.18, 0.18):
        cx_e = int(cx + size * sx)
        cy_e = int(cy - size * 0.15)
        pygame.draw.circle(s, green, (cx_e, cy_e), int(eye_r))
        pygame.draw.circle(s, (250, 250, 250),
                           (cx_e, int(cy - size * 0.17)),
                           int(size * 0.09))
        pygame.draw.circle(s, (20, 20, 20),
                           (int(cx + size * sx * 0.95),
                            int(cy - size * 0.16)),
                           max(2, int(size * 0.045)))
    # Wide smile.
    pygame.draw.arc(s, dark,
                    pygame.Rect(int(cx - size * 0.25), int(cy + size * 0.02),
                                int(size * 0.50), int(size * 0.25)),
                    math.pi + 0.2, 2 * math.pi - 0.2,
                    max(2, size // 35))
    return s


def _clip_guitar(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    cx, cy = size / 2, size / 2
    body = (180, 110, 50)
    dark = (90, 60, 30)
    # Hourglass body — two overlapping circles, bigger on the bottom.
    pygame.draw.circle(s, body,
                       (int(cx), int(cy + size * 0.22)),
                       int(size * 0.22))
    pygame.draw.circle(s, body,
                       (int(cx), int(cy + size * 0.03)),
                       int(size * 0.18))
    # Sound hole.
    pygame.draw.circle(s, (40, 30, 20),
                       (int(cx), int(cy + size * 0.10)),
                       int(size * 0.06))
    # Neck (long rectangle going up).
    pygame.draw.rect(s, dark, pygame.Rect(
        int(cx - size * 0.03), int(cy - size * 0.40),
        int(size * 0.06), int(size * 0.40)))
    # Tuning head.
    pygame.draw.rect(s, body, pygame.Rect(
        int(cx - size * 0.09), int(cy - size * 0.45),
        int(size * 0.18), int(size * 0.10)))
    # Strings on the neck.
    for sx in (-0.015, 0.0, 0.015):
        pygame.draw.line(s, (220, 220, 220),
                         (cx + size * sx, cy - size * 0.38),
                         (cx + size * sx, cy + size * 0.15),
                         max(1, size // 100))
    return s


def _clip_piano(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    cx, cy = size / 2, size / 2
    n_keys = 7
    key_w = size * 0.85 / n_keys
    key_h = size * 0.45
    top = cy - size * 0.10
    left = cx - size * 0.425
    # Top bar (case).
    pygame.draw.rect(s, (90, 60, 40), pygame.Rect(
        int(left), int(top - size * 0.08),
        int(n_keys * key_w), int(size * 0.08)))
    # White keys row.
    for i in range(n_keys):
        kx = left + i * key_w
        pygame.draw.rect(s, (250, 250, 245), pygame.Rect(
            int(kx), int(top), int(key_w - 1), int(key_h)))
        pygame.draw.rect(s, (60, 60, 70), pygame.Rect(
            int(kx), int(top), int(key_w - 1), int(key_h)), 2)
    # Black keys — between specific white keys (after 1, 2, 4, 5, 6).
    black_h = key_h * 0.55
    black_w = key_w * 0.55
    for i in (0, 1, 3, 4, 5):
        bx = left + (i + 1) * key_w - black_w / 2
        pygame.draw.rect(s, (30, 30, 35), pygame.Rect(
            int(bx), int(top), int(black_w), int(black_h)))
    return s


def _clip_saxophone(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    cx, cy = size / 2, size / 2
    brass = (230, 180, 60)
    dark = (140, 100, 30)
    # Tube going down on the right then curling left into the bell.
    pygame.draw.line(s, brass,
                     (cx + size * 0.15, cy - size * 0.35),
                     (cx + size * 0.15, cy + size * 0.10),
                     int(size * 0.10))
    pygame.draw.line(s, brass,
                     (cx + size * 0.15, cy + size * 0.10),
                     (cx - size * 0.20, cy + size * 0.30),
                     int(size * 0.10))
    # Flared bell.
    pygame.draw.polygon(s, brass, [
        (cx - size * 0.30, cy + size * 0.42),
        (cx - size * 0.05, cy + size * 0.20),
        (cx - size * 0.20, cy + size * 0.10),
        (cx - size * 0.42, cy + size * 0.35),
    ])
    pygame.draw.polygon(s, dark, [
        (cx - size * 0.30, cy + size * 0.42),
        (cx - size * 0.05, cy + size * 0.20),
        (cx - size * 0.20, cy + size * 0.10),
        (cx - size * 0.42, cy + size * 0.35),
    ], max(2, size // 50))
    # Mouthpiece at the top.
    pygame.draw.rect(s, dark, pygame.Rect(
        int(cx + size * 0.12), int(cy - size * 0.42),
        int(size * 0.06), int(size * 0.10)))
    # Key dots along the tube.
    for fy in (-0.20, -0.10, 0.0):
        pygame.draw.circle(s, dark,
                           (int(cx + size * 0.12), int(cy + size * fy)),
                           max(2, int(size * 0.025)))
    return s


def _clip_flute(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    cx, cy = size / 2, size / 2
    silver = (200, 200, 210)
    dark = (90, 90, 100)
    # Horizontal tube body.
    pygame.draw.rect(s, silver, pygame.Rect(
        int(cx - size * 0.42), int(cy - size * 0.05),
        int(size * 0.84), int(size * 0.10)))
    pygame.draw.rect(s, dark, pygame.Rect(
        int(cx - size * 0.42), int(cy - size * 0.05),
        int(size * 0.84), int(size * 0.10)), max(2, size // 80))
    # Mouthpiece flange (left).
    pygame.draw.rect(s, silver, pygame.Rect(
        int(cx - size * 0.45), int(cy - size * 0.09),
        int(size * 0.06), int(size * 0.18)))
    # Bell flange (right).
    pygame.draw.rect(s, silver, pygame.Rect(
        int(cx + size * 0.34), int(cy - size * 0.09),
        int(size * 0.10), int(size * 0.18)))
    # Key holes along the tube.
    for fx in (-0.25, -0.10, 0.05, 0.20):
        pygame.draw.circle(s, dark,
                           (int(cx + size * fx), int(cy)),
                           max(2, int(size * 0.025)))
    return s


def _clip_violin(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    cx, cy = size / 2, size / 2
    body = (160, 80, 30)
    dark = (80, 40, 15)
    # Hourglass body via two overlapping ovals.
    pygame.draw.ellipse(s, body, pygame.Rect(
        int(cx - size * 0.22), int(cy - size * 0.10),
        int(size * 0.44), int(size * 0.30)))
    pygame.draw.ellipse(s, body, pygame.Rect(
        int(cx - size * 0.20), int(cy + size * 0.08),
        int(size * 0.40), int(size * 0.30)))
    # F-holes — short vertical slits on either side.
    for sx in (-0.07, 0.07):
        pygame.draw.line(s, dark,
                         (cx + size * sx, cy + size * 0.05),
                         (cx + size * sx, cy + size * 0.20),
                         max(2, size // 60))
    # Neck and scroll.
    pygame.draw.rect(s, dark, pygame.Rect(
        int(cx - size * 0.025), int(cy - size * 0.40),
        int(size * 0.05), int(size * 0.30)))
    pygame.draw.circle(s, dark,
                       (int(cx), int(cy - size * 0.42)),
                       int(size * 0.04))
    # Strings.
    for sx in (-0.012, -0.004, 0.004, 0.012):
        pygame.draw.line(s, (240, 240, 240),
                         (cx + size * sx, cy - size * 0.38),
                         (cx + size * sx, cy + size * 0.18),
                         max(1, size // 120))
    return s


def _clip_drums(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    cx, cy = size / 2, size / 2
    body = (200, 50, 60)
    head = (245, 245, 240)
    rim = (60, 60, 70)
    # Top head (drum skin seen at an angle).
    pygame.draw.ellipse(s, head, pygame.Rect(
        int(cx - size * 0.35), int(cy - size * 0.30),
        int(size * 0.70), int(size * 0.18)))
    pygame.draw.ellipse(s, rim, pygame.Rect(
        int(cx - size * 0.35), int(cy - size * 0.30),
        int(size * 0.70), int(size * 0.18)),
                        max(2, size // 50))
    # Cylindrical body below the head.
    pygame.draw.rect(s, body, pygame.Rect(
        int(cx - size * 0.35), int(cy - size * 0.22),
        int(size * 0.70), int(size * 0.42)))
    # Bottom rim (ellipse on top of the body).
    pygame.draw.ellipse(s, rim, pygame.Rect(
        int(cx - size * 0.35), int(cy + size * 0.10),
        int(size * 0.70), int(size * 0.18)))
    # Tension lugs along the body.
    for fx in (-0.25, -0.13, 0.0, 0.13, 0.25):
        pygame.draw.line(s, rim,
                         (cx + size * fx, cy - size * 0.20),
                         (cx + size * fx, cy + size * 0.18),
                         max(2, size // 60))
    # Crossed drumsticks above the drum.
    stick = (200, 160, 100)
    pygame.draw.line(s, stick,
                     (cx - size * 0.10, cy - size * 0.45),
                     (cx + size * 0.10, cy - size * 0.22),
                     max(2, size // 40))
    pygame.draw.line(s, stick,
                     (cx + size * 0.10, cy - size * 0.45),
                     (cx - size * 0.10, cy - size * 0.22),
                     max(2, size // 40))
    return s


def _clip_percussion(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    cx, cy = size / 2, size / 2
    metal = (210, 180, 70)
    dark = (130, 100, 30)
    # Two cymbals (ellipses seen edge-on) with a stand between.
    for cy_offset in (-0.10, 0.15):
        rect = pygame.Rect(
            int(cx - size * 0.38), int(cy + size * cy_offset - size * 0.05),
            int(size * 0.76), int(size * 0.10))
        pygame.draw.ellipse(s, metal, rect)
        pygame.draw.ellipse(s, dark, rect, max(2, size // 60))
        pygame.draw.circle(s, metal,
                           (int(cx), int(cy + size * cy_offset)),
                           int(size * 0.05))
    # Stand (vertical line).
    pygame.draw.line(s, dark,
                     (cx, cy - size * 0.05),
                     (cx, cy + size * 0.35),
                     max(2, size // 40))
    # Sparkle rays at the cymbal edges to suggest sound.
    for ax in (-0.40, -0.30, 0.30, 0.40):
        pygame.draw.line(s, metal,
                         (cx + size * ax, cy - size * 0.05),
                         (cx + size * ax * 1.15, cy - size * 0.20),
                         max(1, size // 100))
    return s


def _clip_xylophone(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    cx, cy = size / 2, size / 2
    rail = (120, 75, 35)
    # Two rails converging to the right, as the bars get shorter.
    for y0, y1 in ((-0.20, -0.10), (0.20, 0.10)):
        pygame.draw.line(s, rail,
                         (cx - size * 0.42, cy + size * y0),
                         (cx + size * 0.42, cy + size * y1),
                         max(3, size // 30))
    # Rainbow bars, longest (lowest note) on the left.
    colors = ((230, 60, 60), (245, 150, 40), (245, 215, 50),
              (80, 190, 80), (60, 150, 230), (140, 90, 210))
    bar_w = size * 0.10
    for i, color in enumerate(colors):
        x = cx - size * 0.38 + i * size * 0.13
        half = size * (0.30 - i * 0.025)
        rect = pygame.Rect(int(x), int(cy - half), int(bar_w), int(2 * half))
        pygame.draw.rect(s, color, rect, border_radius=max(2, size // 40))
        pygame.draw.circle(s, (240, 240, 240),
                           (int(x + bar_w / 2), int(cy - half * 0.7)),
                           max(1, int(size * 0.012)))
    # Mallet resting across the top-right bars.
    pygame.draw.line(s, (200, 160, 100),
                     (cx + size * 0.05, cy - size * 0.42),
                     (cx + size * 0.40, cy - size * 0.18),
                     max(2, size // 50))
    pygame.draw.circle(s, (230, 60, 60),
                       (int(cx + size * 0.05), int(cy - size * 0.42)),
                       max(3, int(size * 0.05)))
    return s


def _pup(size, fur, ear, muzzle, hat):
    """A puppy's head, set low in the square so ``hat`` (a function of
    the surface, size and centre x) fits on top."""
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    cx, cy = size / 2, size * 0.58
    for dx in (-0.40, 0.18):
        pygame.draw.ellipse(s, ear, pygame.Rect(
            int(cx + size * dx), int(cy - size * 0.22),
            int(size * 0.22), int(size * 0.34)))
    pygame.draw.ellipse(s, fur, pygame.Rect(
        int(cx - size * 0.32), int(cy - size * 0.27),
        int(size * 0.64), int(size * 0.55)))
    pygame.draw.ellipse(s, muzzle, pygame.Rect(
        int(cx - size * 0.18), int(cy + size * 0.03),
        int(size * 0.36), int(size * 0.25)))
    hat(s, size, cx)
    eye_r = max(2, int(size * 0.045))
    for dx in (-0.13, 0.13):
        ex, ey = int(cx + size * dx), int(cy - size * 0.06)
        pygame.draw.circle(s, (30, 20, 10), (ex, ey), eye_r)
        pygame.draw.circle(s, (255, 255, 255),
                           (ex - eye_r // 3, ey - eye_r // 3),
                           max(1, eye_r // 3))
    pygame.draw.ellipse(s, (30, 20, 10), pygame.Rect(
        int(cx - size * 0.06), int(cy + size * 0.06),
        int(size * 0.12), int(size * 0.08)))
    pygame.draw.ellipse(s, (240, 100, 130), pygame.Rect(
        int(cx - size * 0.05), int(cy + size * 0.20),
        int(size * 0.10), int(size * 0.08)))
    return s


def _hat_fire_helmet(s, size, cx):
    pygame.draw.ellipse(s, (215, 45, 40), pygame.Rect(
        int(cx - size * 0.27), int(size * 0.10),
        int(size * 0.54), int(size * 0.36)))
    pygame.draw.ellipse(s, (170, 30, 30), pygame.Rect(
        int(cx - size * 0.38), int(size * 0.29),
        int(size * 0.76), int(size * 0.11)))
    pygame.draw.rect(s, (255, 210, 60), pygame.Rect(
        int(cx - size * 0.25), int(size * 0.24),
        int(size * 0.50), max(2, int(size * 0.04))))


def _hat_hard_hat(s, size, cx):
    pygame.draw.ellipse(s, (250, 165, 30), pygame.Rect(
        int(cx - size * 0.26), int(size * 0.11),
        int(size * 0.52), int(size * 0.34)))
    pygame.draw.rect(s, (255, 205, 110), pygame.Rect(
        int(cx - size * 0.03), int(size * 0.11),
        int(size * 0.06), int(size * 0.20)))
    pygame.draw.ellipse(s, (215, 130, 20), pygame.Rect(
        int(cx - size * 0.32), int(size * 0.30),
        int(size * 0.64), int(size * 0.08)))


def _hat_pilot_cap(s, size, cx):
    pygame.draw.ellipse(s, (130, 85, 50), pygame.Rect(
        int(cx - size * 0.28), int(size * 0.12),
        int(size * 0.56), int(size * 0.34)))
    gy = int(size * 0.30)
    pygame.draw.line(s, (70, 50, 35), (int(cx - size * 0.28), gy),
                     (int(cx + size * 0.28), gy), max(2, int(size * 0.03)))
    for dx in (-0.11, 0.11):
        gx = int(cx + size * dx)
        pygame.draw.circle(s, (150, 150, 160), (gx, gy), int(size * 0.08))
        pygame.draw.circle(s, (170, 220, 250), (gx, gy), int(size * 0.055))


def _clip_pup_fire(size):
    return _pup(size, (180, 130, 80), (110, 70, 30), (225, 185, 130),
                _hat_fire_helmet)


def _clip_pup_builder(size):
    return _pup(size, (170, 170, 175), (95, 95, 105), (220, 220, 225),
                _hat_hard_hat)


def _clip_pup_pilot(size):
    return _pup(size, (235, 215, 170), (190, 140, 90), (250, 240, 215),
                _hat_pilot_cap)


def _clip_fire_truck(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    red, dark = (215, 45, 40), (150, 30, 30)
    # Body and cab, the cab on the right.
    pygame.draw.rect(s, red, pygame.Rect(
        int(size * 0.06), int(size * 0.45), int(size * 0.62), int(size * 0.25)))
    pygame.draw.rect(s, red, pygame.Rect(
        int(size * 0.66), int(size * 0.35), int(size * 0.28), int(size * 0.35)),
        border_radius=max(2, int(size * 0.04)))
    pygame.draw.rect(s, (170, 220, 250), pygame.Rect(
        int(size * 0.74), int(size * 0.40), int(size * 0.15), int(size * 0.12)))
    # Ladder on the roof.
    x0, x1, y = int(size * 0.08), int(size * 0.64), int(size * 0.40)
    rail = max(2, int(size * 0.025))
    pygame.draw.line(s, (200, 200, 205), (x0, y), (x1, y), rail)
    pygame.draw.line(s, (200, 200, 205), (x0, y + int(size * 0.04)),
                     (x1, y + int(size * 0.04)), rail)
    for i in range(7):
        x = x0 + (x1 - x0) * i // 6
        pygame.draw.line(s, (200, 200, 205), (x, y),
                         (x, y + int(size * 0.04)), rail)
    # Blue light on the cab.
    pygame.draw.rect(s, (60, 140, 230), pygame.Rect(
        int(size * 0.76), int(size * 0.29), int(size * 0.10), int(size * 0.06)))
    pygame.draw.rect(s, dark, pygame.Rect(
        int(size * 0.06), int(size * 0.60), int(size * 0.88), int(size * 0.04)))
    for wx in (0.22, 0.78):
        c = (int(size * wx), int(size * 0.72))
        pygame.draw.circle(s, (40, 40, 45), c, int(size * 0.10))
        pygame.draw.circle(s, (170, 170, 175), c, int(size * 0.04))
    return s


def _clip_doghouse(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    cx = size / 2
    pygame.draw.rect(s, (205, 145, 85), pygame.Rect(
        int(cx - size * 0.34), int(size * 0.40),
        int(size * 0.68), int(size * 0.52)))
    pygame.draw.polygon(s, (175, 60, 50), [
        (cx - size * 0.46, size * 0.44),
        (cx, size * 0.08),
        (cx + size * 0.46, size * 0.44),
    ])
    door = pygame.Rect(int(cx - size * 0.16), int(size * 0.54),
                       int(size * 0.32), int(size * 0.38))
    pygame.draw.ellipse(s, (70, 40, 25), pygame.Rect(
        door.x, door.y - door.w // 2, door.w, door.w))
    pygame.draw.rect(s, (70, 40, 25), door)
    return s


def _clip_muddy_pig(size):
    s = _clip_pig(size)
    cx = size / 2
    mud = (125, 85, 50)
    for dx, y, w, h in ((0.10, 0.36, 0.11, 0.07), (-0.25, 0.60, 0.10, 0.07),
                        (0.17, 0.68, 0.08, 0.06)):
        pygame.draw.ellipse(s, mud, pygame.Rect(
            int(cx + size * dx), int(size * y), int(size * w), int(size * h)))
    return s


def _clip_piglet(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    small = _clip_pig(int(size * 0.72))
    s.blit(small, ((size - small.get_width()) // 2,
                   size - small.get_height()))
    return s


def _clip_puddle(size):
    s = pygame.Surface((size, size), pygame.SRCALPHA)
    pygame.draw.ellipse(s, (120, 85, 50), pygame.Rect(
        int(size * 0.04), int(size * 0.58), int(size * 0.92), int(size * 0.30)))
    pygame.draw.ellipse(s, (150, 110, 70), pygame.Rect(
        int(size * 0.20), int(size * 0.63), int(size * 0.40), int(size * 0.10)))
    for x, y, r in ((0.16, 0.50, 0.035), (0.84, 0.48, 0.03),
                    (0.74, 0.40, 0.022), (0.26, 0.41, 0.02)):
        pygame.draw.circle(s, (120, 85, 50), (int(size * x), int(size * y)),
                           max(2, int(size * r)))
    return s


CLIPART_BUILDERS = [
    _clip_sun, _clip_heart, _clip_star, _clip_cloud, _clip_flower,
    _clip_lightning, _clip_balloon, _clip_snowflake, _clip_music_note,
    _clip_apple, _clip_bell, _clip_arrow,
    _clip_dog, _clip_cat, _clip_cow, _clip_owl, _clip_bird, _clip_frog,
    _clip_sheep, _clip_pig,
    _clip_guitar, _clip_piano, _clip_saxophone, _clip_flute,
    _clip_violin, _clip_drums, _clip_percussion, _clip_xylophone,
    _clip_pup_fire, _clip_pup_builder, _clip_pup_pilot, _clip_fire_truck,
    _clip_doghouse, _clip_muddy_pig, _clip_piglet, _clip_puddle,
]
# Named indices so the keyed-clip tables read as something other than
# a sea of magic numbers. Indices match the order in CLIPART_BUILDERS.
CLIP_SUN = 0
CLIP_HEART = 1
CLIP_STAR = 2
CLIP_CLOUD = 3
CLIP_FLOWER = 4
CLIP_LIGHTNING = 5
CLIP_BALLOON = 6
CLIP_SNOWFLAKE = 7
CLIP_MUSIC = 8
CLIP_APPLE = 9
CLIP_BELL = 10
CLIP_ARROW = 11
CLIP_DOG = 12
CLIP_CAT = 13
CLIP_COW = 14
CLIP_OWL = 15
CLIP_BIRD = 16
CLIP_FROG = 17
CLIP_SHEEP = 18
CLIP_PIG = 19
CLIP_GUITAR = 20
CLIP_PIANO = 21
CLIP_SAXOPHONE = 22
CLIP_FLUTE = 23
CLIP_VIOLIN = 24
CLIP_DRUMS = 25
CLIP_PERCUSSION = 26
CLIP_XYLOPHONE = 27
CLIP_PUP_FIRE = 28
CLIP_PUP_BUILDER = 29
CLIP_PUP_PILOT = 30
CLIP_FIRE_TRUCK = 31
CLIP_DOGHOUSE = 32
CLIP_MUDDY_PIG = 33
CLIP_PIGLET = 34
CLIP_PUDDLE = 35

# Themes whose characters take part in the target games. "mascots" are
# (clip, keyed sample) pairs: the characters fill the sequence games'
# strip and pop out of "home" in whack-a-mole, and a hit plays the sample
# of the character it brings in place of the chime. The row-complete
# fanfare throws "fanfare" clips.
THEME_CAST = {
    "pups": {
        "mascots": ((CLIP_PUP_FIRE, "dog"), (CLIP_PUP_BUILDER, "dog"),
                    (CLIP_PUP_PILOT, "dog")),
        "home": CLIP_DOGHOUSE,
        "fanfare": (CLIP_PUP_FIRE, CLIP_PUP_BUILDER, CLIP_PUP_PILOT,
                    CLIP_FIRE_TRUCK),
    },
    "farm": {
        "mascots": ((CLIP_PIG, "pig"), (CLIP_COW, "cow"),
                    (CLIP_SHEEP, "sheep"), (CLIP_MUDDY_PIG, "pig"),
                    (CLIP_CAT, "cat"), (CLIP_PIGLET, "pig")),
        "home": CLIP_PUDDLE,
        "fanfare": (CLIP_PIG, CLIP_COW, CLIP_SHEEP, CLIP_CAT, CLIP_PUDDLE),
    },
}


# ---------------------------------------------------------------------------
# Audio: a tiny synthesizer that produces short, friendly notes
# ---------------------------------------------------------------------------

SAMPLE_RATE = 44100  # pygame's default — keeps numpy synthesis and mixer in sync
# Diatonic C major across 2 octaves. Indexed so digits 0..9 map to the
# first 10 notes (C D E F G A B C D E), and stays consonant with
# toddler letter-mashing.
DIATONIC = [
    261.63, 293.66, 329.63, 349.23, 392.00, 440.00, 493.88,  # C4..B4
    523.25, 587.33, 659.25, 698.46, 783.99, 880.00, 987.77,  # C5..B5
]


def _to_sound(samples):
    """Take a float array in [-1, 1] and turn it into a pygame Sound.

    Applies a 1.5ms fade-in and a 10ms fade-out so the first/last samples
    reach zero — even if the caller's envelope isn't there yet. A non-
    zero first sample produces a DC click; a still-loud last sample
    produces a softer but audible "cut off" when the Sound ends mid-
    decay (several of our synths only decay to 10–50% by `duration`).
    10ms is well below perception as latency but long enough that
    truncated tails sound natural on small Pi speakers."""
    s = np.clip(samples, -1.0, 1.0).astype(np.float32, copy=True)
    fade_in = max(1, int(SAMPLE_RATE * 0.0015))
    fade_out = max(1, int(SAMPLE_RATE * 0.010))
    if len(s) > fade_in:
        s[:fade_in] *= np.linspace(0.0, 1.0, fade_in)
    if len(s) > fade_out:
        s[-fade_out:] *= np.linspace(1.0, 0.0, fade_out)
    s16 = (s * 32767).astype(np.int16)
    stereo = np.column_stack([s16, s16])
    return pygame.sndarray.make_sound(stereo)


def _make_piano(freq, duration=0.13):
    """Tight handpan-flavoured ping. Same inharmonic partial structure
    as a handpan, but decays are aggressive enough that the note is
    essentially silent by 0.13s — feels like a tap on a small steel
    drum, not a struck bowl. No tail to mask the next key press."""
    n = int(SAMPLE_RATE * duration)
    t = np.linspace(0.0, duration, n, endpoint=False)
    wave = np.zeros(n)

    partials = [
        (1.000, 1.00, 20.0),
        (2.012, 0.55, 28.0),
        (3.020, 0.32, 38.0),
        (4.030, 0.17, 55.0),
    ]
    if freq <= 700:
        partials.append((5.500, 0.10, 80.0))

    for ratio, amp, decay in partials:
        f = freq * ratio
        wave += amp * np.exp(-decay * t) * np.sin(2 * np.pi * f * t)

    # 1.5ms fade-in — just enough to suppress the click of starting a
    # sine at non-zero amplitude. Anything longer feels delayed.
    attack_n = max(1, int(SAMPLE_RATE * 0.0015))
    env = np.ones(n)
    env[:attack_n] = np.linspace(0.0, 1.0, attack_n)

    wave /= max(np.max(np.abs(wave)), 1e-6)
    return _to_sound(wave * env * 0.240)


def _make_swoosh(start_freq, end_freq, duration=0.22):
    """Frequency sweep with filtered noise — light air movement."""
    n = int(SAMPLE_RATE * duration)
    t = np.linspace(0.0, duration, n, endpoint=False)
    freq = start_freq * (end_freq / start_freq) ** (t / duration)
    phase = np.cumsum(2 * np.pi * freq / SAMPLE_RATE)
    wave = np.sin(phase) * 0.6
    noise = np.random.normal(0, 0.3, n)
    k = np.ones(16) / 16
    wave += np.convolve(noise, k, mode='same') * 0.4
    env = np.exp(-3 * t) * (1 - np.exp(-50 * t))
    return _to_sound(wave * env * 0.160)


def _make_boom(duration=0.32):
    """Deep thump for space bar / heavy actions."""
    n = int(SAMPLE_RATE * duration)
    t = np.linspace(0.0, duration, n, endpoint=False)
    freq = 100 * np.exp(-4 * t) + 50
    phase = np.cumsum(2 * np.pi * freq / SAMPLE_RATE)
    wave = np.sin(phase) * 0.85
    # Softer + shorter noise transient. The old 0.35-std × 8ms burst was
    # itself audible as crackle, especially through small speakers.
    click_n = max(1, int(SAMPLE_RATE * 0.004))
    wave[:click_n] += np.random.normal(0, 0.15, click_n)
    env = np.exp(-4.5 * t)
    return _to_sound(wave * env * 0.275)


def _make_chime(freq=880, duration=0.7):
    """Bell-like inharmonic chime for Enter."""
    n = int(SAMPLE_RATE * duration)
    t = np.linspace(0.0, duration, n, endpoint=False)
    wave = np.zeros(n)
    for ratio, amp, decay in [(1.0, 1.0, 3.0), (2.756, 0.55, 5.0),
                              (5.404, 0.35, 7.0), (8.933, 0.22, 10.0)]:
        wave += amp * np.sin(2 * np.pi * freq * ratio * t) * np.exp(-decay * t)
    wave /= max(np.max(np.abs(wave)), 1e-6)
    return _to_sound(wave * 0.200)


def _make_pop(duration=0.10):
    """Quick high pop for backspace."""
    n = int(SAMPLE_RATE * duration)
    t = np.linspace(0.0, duration, n, endpoint=False)
    freq = 800 * np.exp(-18 * t) + 200
    phase = np.cumsum(2 * np.pi * freq / SAMPLE_RATE)
    wave = np.sin(phase)
    env = np.exp(-18 * t)
    return _to_sound(wave * env * 0.200)


def _make_boing(duration=0.35):
    """Cartoon spring 'boing' for surprises."""
    n = int(SAMPLE_RATE * duration)
    t = np.linspace(0.0, duration, n, endpoint=False)
    # Pitch wobbles down with damped oscillation
    pitch = 600 * np.exp(-3 * t) + 150 + 200 * np.exp(-5 * t) * np.sin(2 * np.pi * 9 * t)
    phase = np.cumsum(2 * np.pi * pitch / SAMPLE_RATE)
    wave = np.sin(phase) * 0.5 + np.sin(2 * phase) * 0.25
    env = np.exp(-3 * t)
    return _to_sound(wave * env * 0.175)


def _make_nope(duration=0.28):
    """Soft 'uh-uh' for wrong inputs in game modes: two short descending
    sine pulses (A4 → E4) with half-sine bell envelopes. Quiet on purpose
    — meant to nudge, not scold."""
    n = int(SAMPLE_RATE * duration)
    wave = np.zeros(n)
    pulse_n = int(SAMPLE_RATE * 0.08)
    for start_s, freq in ((0.00, 440.0), (0.14, 330.0)):
        s = int(SAMPLE_RATE * start_s)
        e = min(n, s + pulse_n)
        if e <= s:
            continue
        seg_n = e - s
        tt = np.linspace(0.0, seg_n / SAMPLE_RATE, seg_n, endpoint=False)
        env = np.sin(np.pi * np.linspace(0.0, 1.0, seg_n))
        wave[s:e] += np.sin(2 * np.pi * freq * tt) * env
    return _to_sound(wave * 0.110)


# ---------- Animal sounds (synthesized, no sample files) ----------

def _make_bird(duration=0.20):
    n = int(SAMPLE_RATE * duration)
    t = np.linspace(0.0, duration, n, endpoint=False)
    # Fast warble around 2.5 kHz
    freq = 2500 + 800 * np.sin(2 * np.pi * 28 * t) + 60 * np.sin(2 * np.pi * 70 * t)
    phase = np.cumsum(2 * np.pi * freq / SAMPLE_RATE)
    wave = np.sin(phase)
    env = np.exp(-9 * t) * (1 - np.exp(-40 * t))
    return _to_sound(wave * env * 0.150)


def _make_frog(duration=0.32):
    n = int(SAMPLE_RATE * duration)
    t = np.linspace(0.0, duration, n, endpoint=False)
    base = 85
    wave = np.zeros(n)
    for h in (1, 2, 3, 4, 5, 6):
        wave += np.sin(2 * np.pi * base * h * t) / h
    wave /= max(np.max(np.abs(wave)), 1e-6)
    # Two smooth Gaussian pulses (no hard gates — those click).
    def pulse(center, width=0.035):
        return np.exp(-((t - center) / width) ** 2)
    env = pulse(0.05) + pulse(0.22)
    return _to_sound(wave * env * 0.275)


def _make_dog(duration=0.24):
    n = int(SAMPLE_RATE * duration)
    t = np.linspace(0.0, duration, n, endpoint=False)
    pitch = 150 + 90 * np.exp(-18 * t)
    phase = np.cumsum(2 * np.pi * pitch / SAMPLE_RATE)
    wave = (np.sin(phase) + 0.5 * np.sin(2 * phase)
            + 0.3 * np.sin(3 * phase) + 0.2 * np.sin(4 * phase))
    wave /= max(np.max(np.abs(wave)), 1e-6)
    wave = wave * 0.7 + np.random.normal(0, 0.3, n) * 0.3
    # Smooth attack + decay (was piecewise np.where with a slope kink).
    env = (1 - np.exp(-35 * t)) * np.exp(-5 * t)
    return _to_sound(wave * env * 0.190)


def _make_cat(duration=0.42):
    n = int(SAMPLE_RATE * duration)
    t = np.linspace(0.0, duration, n, endpoint=False)
    # "Meee-ow" — rise then fall
    pitch = 280 + 220 * np.sin(np.pi * t / duration)
    phase = np.cumsum(2 * np.pi * pitch / SAMPLE_RATE)
    wave = (np.sin(phase) * 0.45 + np.sin(2 * phase) * 0.30
            + np.sin(3 * phase) * 0.18)
    env = np.exp(-3 * t) * (1 - np.exp(-30 * t))
    return _to_sound(wave * env * 0.190)


def _make_owl(duration=0.60):
    n = int(SAMPLE_RATE * duration)
    t = np.linspace(0.0, duration, n, endpoint=False)
    pitch = 220
    wave = np.sin(2 * np.pi * pitch * t) * 0.85 + np.random.normal(0, 0.1, n)
    # Two Gaussian "hoots" — smooth at every t, so the envelope never
    # has a discontinuity. (The previous version used hard-gated tent
    # functions which produced a click each hoot.)
    def hoot(center, width=0.07):
        return np.exp(-((t - center) / width) ** 2)
    env = hoot(0.10) * 0.95 + hoot(0.42) * 0.95
    return _to_sound(wave * env * 0.175)


def _make_cow(duration=0.70):
    n = int(SAMPLE_RATE * duration)
    t = np.linspace(0.0, duration, n, endpoint=False)
    pitch = 115 + 18 * np.sin(2 * np.pi * 1.8 * t)
    phase = np.cumsum(2 * np.pi * pitch / SAMPLE_RATE)
    wave = (np.sin(phase) * 0.50 + np.sin(2 * phase) * 0.30
            + np.sin(3 * phase) * 0.18)
    env = (1 - np.exp(-15 * t)) * np.exp(-1.8 * t)
    return _to_sound(wave * env * 0.210)


def _make_sheep(duration=0.50):
    """Wobbly 'baa' — pitched buzz with vibrato that drops at the end."""
    n = int(SAMPLE_RATE * duration)
    t = np.linspace(0.0, duration, n, endpoint=False)
    # Pitch slides from ~340 Hz down to ~260 Hz with fast vibrato.
    pitch = 300 + 40 * (1 - t / duration) + 22 * np.sin(2 * np.pi * 14 * t)
    phase = np.cumsum(2 * np.pi * pitch / SAMPLE_RATE)
    wave = np.sin(phase) * 0.55 + np.sin(2 * phase) * 0.35
    env = (1 - np.exp(-30 * t)) * np.exp(-2.6 * t)
    return _to_sound(wave * env * 0.200)


def _make_pig(duration=0.32):
    """Snorty 'oink' — saw-ish buzz with two punchy attacks."""
    n = int(SAMPLE_RATE * duration)
    t = np.linspace(0.0, duration, n, endpoint=False)
    pitch = 180 + 80 * np.exp(-8 * t)
    phase = np.cumsum(2 * np.pi * pitch / SAMPLE_RATE)
    wave = (np.sin(phase) * 0.45 + np.sin(2 * phase) * 0.30
            + np.sin(3 * phase) * 0.20)
    # Two grunts via Gaussian bursts.
    def grunt(center, width=0.04):
        return np.exp(-((t - center) / width) ** 2)
    env = grunt(0.05) * 0.95 + grunt(0.20) * 0.90
    return _to_sound(wave * env * 0.220)


# ---------- Instrument fallbacks (used when the bundled samples are
# ---------- missing from /opt/smashbox/sounds/instruments/).
# These are simple, recognizable-shape timbres rather than realistic
# instrument models — good enough as a fallback path so the kiosk still
# makes the "right" sound when the user hits the instrument key.

def _make_guitar(duration=0.50):
    """Plucked-string ping at G3 — exponential-decaying harmonic stack."""
    n = int(SAMPLE_RATE * duration)
    t = np.linspace(0.0, duration, n, endpoint=False)
    freq = 196.0  # G3
    wave = np.zeros(n)
    for ratio, amp, decay in [(1.0, 1.00, 2.5), (2.0, 0.50, 4.0),
                              (3.0, 0.30, 6.0), (4.0, 0.15, 9.0)]:
        wave += amp * np.exp(-decay * t) * np.sin(2 * np.pi * freq * ratio * t)
    wave /= max(np.max(np.abs(wave)), 1e-6)
    return _to_sound(wave * 0.220)


def _make_piano_hit(duration=0.50):
    """Single piano-like hit at C4. Re-uses the handpan-flavoured
    _make_piano synth (the default smash voice) but tuned to a fixed
    pitch and given a longer duration for a natural decay."""
    return _make_piano(DIATONIC[0], duration=duration)


def _make_sax(duration=0.55):
    """Reedy A3 sustain — odd-harmonic stack with 6 Hz vibrato."""
    n = int(SAMPLE_RATE * duration)
    t = np.linspace(0.0, duration, n, endpoint=False)
    freq = 220.0  # A3
    vib = 5.0 * np.sin(2 * np.pi * 6 * t)
    phase = np.cumsum(2 * np.pi * (freq + vib) / SAMPLE_RATE)
    wave = np.zeros(n)
    for h, amp in [(1, 1.00), (2, 0.50), (3, 0.33), (4, 0.25), (5, 0.20)]:
        wave += amp * np.sin(phase * h)
    wave /= max(np.max(np.abs(wave)), 1e-6)
    env = (1 - np.exp(-20 * t)) * np.exp(-2.5 * t)
    return _to_sound(wave * env * 0.180)


def _make_flute(duration=0.55):
    """Pure C5 sine + filtered breath noise."""
    n = int(SAMPLE_RATE * duration)
    t = np.linspace(0.0, duration, n, endpoint=False)
    freq = 523.25  # C5
    wave = np.sin(2 * np.pi * freq * t) * 0.7
    noise = np.random.normal(0, 0.15, n)
    k = np.ones(8) / 8
    wave += np.convolve(noise, k, mode='same') * 0.3
    env = (1 - np.exp(-15 * t)) * np.exp(-2.0 * t)
    return _to_sound(wave * env * 0.170)


def _make_violin(duration=0.55):
    """Bowed A4 — saw-like via harmonic stack with vibrato."""
    n = int(SAMPLE_RATE * duration)
    t = np.linspace(0.0, duration, n, endpoint=False)
    freq = 440.0  # A4
    vib = 3.0 * np.sin(2 * np.pi * 5 * t)
    phase = np.cumsum(2 * np.pi * (freq + vib) / SAMPLE_RATE)
    wave = np.zeros(n)
    for h in range(1, 7):
        wave += (1.0 / h) * np.sin(phase * h)
    wave /= max(np.max(np.abs(wave)), 1e-6)
    env = (1 - np.exp(-12 * t)) * np.exp(-2.5 * t)
    return _to_sound(wave * env * 0.160)


def _make_drum(duration=0.30):
    """Snare-flavoured hit — low pitched thud + noise burst."""
    n = int(SAMPLE_RATE * duration)
    t = np.linspace(0.0, duration, n, endpoint=False)
    freq = 120 * np.exp(-12 * t) + 80
    phase = np.cumsum(2 * np.pi * freq / SAMPLE_RATE)
    thud = np.sin(phase) * 0.6
    noise = np.random.normal(0, 0.7, n)
    env = np.exp(-22 * t)
    return _to_sound((thud + noise) * env * 0.240)


def _make_perc(duration=0.18):
    """Closed hi-hat — bright high-passed noise with very fast decay.
    Cheap high-pass: subtract a moving-average of the noise to remove
    low-frequency content, leaving the hiss in the upper register."""
    n = int(SAMPLE_RATE * duration)
    t = np.linspace(0.0, duration, n, endpoint=False)
    noise = np.random.normal(0, 0.8, n)
    k = np.ones(40) / 40
    smoothed = np.convolve(noise, k, mode='same')
    high = noise - smoothed
    env = np.exp(-26 * t)
    return _to_sound(high * env * 0.250)


def _make_xylophone(freq, duration=0.40):
    """Struck wooden bar: fundamental plus the bar's inharmonic
    ~3.9x partial, which decays much faster than the body."""
    n = int(SAMPLE_RATE * duration)
    t = np.linspace(0.0, duration, n, endpoint=False)
    wave = (np.sin(2 * np.pi * freq * t) * np.exp(-9 * t)
            + 0.4 * np.sin(2 * np.pi * freq * 3.93 * t) * np.exp(-30 * t))
    wave /= max(np.max(np.abs(wave)), 1e-6)
    return _to_sound(wave * 0.220)


def _make_keyed_fallbacks():
    """Synth stand-ins for the recorded samples, keyed by the basenames
    used in Smashbox._KEY_CYCLES_TABLE."""
    return {
        "bird":  _make_bird(),
        "cat":   _make_cat(),
        "cow":   _make_cow(),
        "dog":   _make_dog(),
        "frog":  _make_frog(),
        "owl":   _make_owl(),
        "pig":   _make_pig(),
        "sheep": _make_sheep(),
        "guitar":     _make_guitar(),
        "piano":      _make_piano_hit(),
        "saxophone":  _make_sax(),
        "flute":      _make_flute(),
        "violin":     _make_violin(),
        "drums":      _make_drum(),
        "percussion": _make_perc(),
        "xylophone-1": _make_xylophone(DIATONIC[7]),
        "xylophone-2": _make_xylophone(DIATONIC[9]),
    }




# ---------------------------------------------------------------------------
# Particles and floating letters
# ---------------------------------------------------------------------------

_SIZE_BUCKETS = (12, 18, 26)


def _shape_bucket(size: float) -> int:
    if size <= 14:
        return _SIZE_BUCKETS[0]
    if size <= 22:
        return _SIZE_BUCKETS[1]
    return _SIZE_BUCKETS[2]


def _make_shape_sprite(shape: str, color: tuple, size: int) -> "pygame.Surface":
    pad = int(size * 2.6)
    s = pygame.Surface((pad, pad), pygame.SRCALPHA)
    cx = cy = pad / 2
    if shape == "rect":
        pygame.draw.rect(
            s, color,
            pygame.Rect(int(cx - size), int(cy - size / 2), size * 2, size))
    elif shape == "bubble":
        pygame.draw.circle(s, color, (int(cx), int(cy)), size,
                           width=max(2, size // 6))
        pygame.draw.circle(s, (255, 255, 255, 180),
                           (int(cx - size / 3), int(cy - size / 3)),
                           max(1, size // 5))
    elif shape == "star":
        pts = []
        for i in range(10):
            r = size if i % 2 == 0 else size * 0.45
            a = i * math.pi / 5 - math.pi / 2
            pts.append((cx + math.cos(a) * r, cy + math.sin(a) * r))
        pygame.draw.polygon(s, color, pts)
    elif shape == "fish":
        w, h = size * 2, size
        pygame.draw.ellipse(s, color,
                            (int(cx - w / 2), int(cy - h / 2), w, h))
        pygame.draw.polygon(s, color, [
            (cx + w / 2, cy),
            (cx + w, cy - h / 2),
            (cx + w, cy + h / 2),
        ])
        pygame.draw.circle(s, (20, 20, 30),
                           (int(cx - w / 4), int(cy - h / 8)),
                           max(2, h // 8))
    elif shape == "bone":
        r = max(2, size // 3)
        pygame.draw.rect(s, color, pygame.Rect(
            int(cx - size * 0.8), int(cy - r * 0.6), int(size * 1.6), int(r * 1.2)))
        for ex in (-0.8, 0.8):
            for ey in (-0.5, 0.5):
                pygame.draw.circle(s, color, (int(cx + size * ex),
                                              int(cy + r * ey * 1.6)), r)
    elif shape == "blob":
        pygame.draw.circle(s, color, (int(cx), int(cy)), int(size * 0.8))
        pygame.draw.circle(s, color, (int(cx + size * 0.6),
                                      int(cy - size * 0.3)), int(size * 0.45))
        pygame.draw.circle(s, color, (int(cx - size * 0.55),
                                      int(cy + size * 0.35)), int(size * 0.4))
    else:
        pygame.draw.circle(s, color, (int(cx), int(cy)), size)
    # No convert_alpha — Texture.from_surface handles GPU-format conversion
    # itself, and convert_alpha requires a legacy display Surface which
    # the Window+Renderer pipeline doesn't create.
    return s


class Particle:
    __slots__ = ("x", "y", "vx", "vy", "life", "max_life", "color",
                 "size", "shape", "_grav")

    def __init__(self, x, y, vx, vy, life, color, size, shape):
        self.x = x
        self.y = y
        self.vx = vx
        self.vy = vy
        self.life = life
        self.max_life = life
        self.color = color
        self.size = size
        self.shape = shape
        # Pre-baked gravity term so update() avoids the branch.
        self._grav = 220.0 if shape == "rect" else -60.0 if shape == "bubble" else 30.0

    def update(self, dt):
        self.x += self.vx * dt
        self.y += self.vy * dt
        self.vy += self._grav * dt
        self.vx *= (1 - 0.6 * dt)
        self.life -= dt

    @property
    def alive(self):
        return self.life > 0

    def draw(self, renderer, tex_cache):
        # GPU draw: texture lookup, alpha mod, hardware-accelerated copy.
        # Roughly an order of magnitude faster than a CPU SRCALPHA blit.
        # dstrect is a tuple, not a pygame.Rect — saves the per-frame
        # Rect allocation across 60+ particles.
        tex, w, h = tex_cache[(self.shape, self.color,
                               _shape_bucket(self.size))]
        frac = self.life / self.max_life
        tex.alpha = 255 if frac >= 1.0 else int(255 * max(0.0, frac))
        tex.draw(dstrect=(int(self.x - w / 2),
                          int(self.y - h / 2), w, h))


class FloatingSprite:
    """A pre-built texture (a letter, clip-art, etc.) that floats and
    fades. Holds size + angle baked in at spawn — `draw()` is one GPU
    copy with alpha modulation and hardware rotation."""
    __slots__ = ("tex", "w", "h", "x", "y", "vx", "vy",
                 "life", "max_life", "angle")

    def __init__(self, tex, w, h, x, y, life=2.0, vy_bias=-80, angle=0.0):
        self.tex = tex
        self.w = w
        self.h = h
        self.x = x
        self.y = y
        a = random.uniform(0, math.tau)
        speed = random.uniform(40, 110)
        self.vx = math.cos(a) * speed
        self.vy = math.sin(a) * speed + vy_bias
        self.life = self.max_life = life
        self.angle = angle

    def update(self, dt):
        self.x += self.vx * dt
        self.y += self.vy * dt
        self.vy += 35 * dt
        self.vx *= (1 - 0.4 * dt)
        self.life -= dt

    @property
    def alive(self):
        return self.life > 0

    def draw(self, renderer):
        frac = self.life / self.max_life
        self.tex.alpha = 255 if frac >= 1.0 else int(255 * max(0.0, frac))
        self.tex.draw(dstrect=(int(self.x - self.w / 2),
                               int(self.y - self.h / 2),
                               self.w, self.h),
                      angle=self.angle)


# Rotation is applied by the GPU at draw time (via FloatingSprite's
# `angle` attribute stored at spawn), so we never pre-rotate.


# ---------------------------------------------------------------------------
# Sequence games: counting and the alphabet
# ---------------------------------------------------------------------------

# The sequence games and the items each one is played through, in order.
# Danish convention: the count starts at 1.
SEQUENCES = {
    "counting": tuple(str(n) for n in range(1, 10)),
    "counting-30": tuple(str(n) for n in range(1, 31)),
    "alphabet": tuple("ABCDEFGHIJKLMNOPQRSTUVWXYZ"),
}
# The key that starts a completed row over. "0" is not part of the count;
# the alphabet's reset key is its first letter, which then also counts.
SEQUENCE_RESET = {"counting": "0", "counting-30": "0", "alphabet": "A"}
COUNT_ROW_LEN = 10


def count_press(number: str, typed: str, char: str) -> str | None:
    """The digits typed toward ``number`` once ``char`` is pressed, or
    None when ``char`` is not the next digit. A number is typed digit by
    digit, so 12 takes a 1 and then a 2. A key that does not continue the
    number but is its first digit starts the number over from that key, so
    1, 1, 0 counts as 10 while 1, 1 counts as 11."""
    if len(typed) < len(number) and char == number[len(typed)]:
        return typed + char
    if char == number[0]:
        return char
    return None


def count_row_layout(end: int, w: int, h: int) -> list[tuple[int, int, int]]:
    """Centre ``(n, x, y)`` of each number in the progress strip at the
    bottom of the screen: one row for 1..9, rows of COUNT_ROW_LEN for
    longer counts, the last row nearest the bottom edge."""
    per_row = end if end <= COUNT_ROW_LEN else COUNT_ROW_LEN
    rows = (end + per_row - 1) // per_row
    band_left, band_w = w * 0.10, w * 0.80
    cell_w = band_w / per_row
    row_h = h * 0.08
    bottom = h * 0.90 if rows > 1 else h * 0.86
    cells = []
    for n in range(1, end + 1):
        row, col = divmod(n - 1, per_row)
        y = bottom - (rows - 1 - row) * row_h
        cells.append((n, int(band_left + cell_w * (col + 0.5)), int(y)))
    return cells


# ---------------------------------------------------------------------------
# Shell game: a pretend terminal
# ---------------------------------------------------------------------------

# The pretend terminal's colours, a dark blue-grey scheme.
SH_BG = (46, 52, 64)
SH_PANEL = (59, 66, 82)
SH_DIM = (76, 86, 106)
SH_FG = (216, 222, 233)
SH_FROST = (136, 192, 208)
SH_GREEN = (163, 190, 140)
SH_YELLOW = (235, 203, 139)
SH_RAINBOW = ((191, 97, 106), (208, 135, 112), (235, 203, 139),
              (163, 190, 140), (136, 192, 208), (180, 142, 173))

# Letter → (clip, Danish word): the picture a typed letter shows in the
# shell's picture pane and in the output of a line it is in.
SHELL_WORDS = {
    "b": (CLIP_BALLOON, "ballon"),
    "f": (CLIP_FROG, "frø"),
    "g": (CLIP_PIG, "gris"),
    "h": (CLIP_DOG, "hund"),
    "k": (CLIP_CAT, "kat"),
    "l": (CLIP_LIGHTNING, "lyn"),
    "m": (CLIP_MUSIC, "musik"),
    "s": (CLIP_SUN, "sol"),
    "t": (CLIP_DRUMS, "tromme"),
    "u": (CLIP_OWL, "ugle"),
    "v": (CLIP_VIOLIN, "violin"),
    "x": (CLIP_XYLOPHONE, "xylofon"),
}

# A span of a shell line: (kind, value, fg, bg). "text" draws the string
# value, "arrow" a powerline separator pointing right in fg on bg, "clip"
# the clip-art number value. bg None leaves the background showing.
SHELL_PROMPT = (
    ("text", " smashbox ", SH_BG, SH_FROST),
    ("arrow", None, SH_FROST, SH_PANEL),
    ("text", " ~ ", SH_FG, SH_PANEL),
    ("arrow", None, SH_PANEL, None),
    ("text", " ", SH_FG, None),
)


def span_cells(span: tuple) -> int:
    """The width of a span in terminal cells."""
    kind, value = span[0], span[1]
    if kind == "text":
        return len(value)
    return 2 if kind == "clip" else 1


SHELL_PROMPT_CELLS = sum(span_cells(sp) for sp in SHELL_PROMPT)
# The number of games, for the shell's help; tests/test_games.py checks it
# against Smashbox.GAME_STATES, which is defined further down.
SHELL_GAMES = 6


class Shell:
    """The shell game's state, a pretend terminal: the lines printed so
    far, each a list of spans, the line being typed, and the progress
    bars still running. Enter prints the line back in rainbow colours,
    the pictures of its letters and a progress bar; "clear", "ls",
    "help", "date" and "whoami" do what their names say. Nothing here
    draws; Smashbox renders the spans."""

    MAX_LINES = 200
    JOB_SECS = 1.5

    def __init__(self, cols: int = 60):
        self.cols = cols
        self.lines: list[list[tuple]] = []
        self.input = ""
        self.last = ""        # the last character typed
        self.version = 0      # bumped on every change, for render caches
        self.jobs: list[list] = []   # [line, started, name, cells filled]

    def _emit(self, spans: list[tuple]) -> list[tuple]:
        self.lines.append(spans)
        del self.lines[:-self.MAX_LINES]
        return spans

    def type(self, char: str, now: float) -> None:
        if len(char) != 1 or not char.isprintable():
            return
        self.last = char
        self.input += char
        if SHELL_PROMPT_CELLS + len(self.input) >= self.cols - 1:
            # A held key would run off the line; run what was typed.
            self.enter(now)
        self.version += 1

    def backspace(self) -> None:
        if self.input:
            self.input = self.input[:-1]
            self.version += 1

    def enter(self, now: float) -> None:
        line, self.input = self.input, ""
        self._emit([*SHELL_PROMPT, ("text", line, SH_FG, None)])
        self.run(line.strip(), now)
        self.version += 1

    def run(self, cmd: str, now: float) -> None:
        word = cmd.lower()
        if not word:
            return
        if word == "clear":
            self.lines.clear()
            self.jobs.clear()
        elif word == "help":
            for keys, what in (("Enter", "run the line"),
                               ("Backspace", "erase a letter"),
                               (f"Ctrl+1..{SHELL_GAMES}", "pick a game"),
                               (f"Shift+1..{len(THEME_ORDER)}", "pick a theme"),
                               ("Ctrl+G", "next game"),
                               ("Ctrl+T", "next theme")):
                self._emit([("text", f" {keys} ", SH_BG, SH_YELLOW),
                            ("text", f" {what}", SH_FG, None)])
        elif word == "ls":
            self._pictures("".join(SHELL_WORDS))
        elif word == "date":
            self._emit([("text", time.strftime("%A %d %B %Y  %H:%M"),
                         SH_FROST, None)])
        elif word == "whoami":
            self._emit([("text", "smashbox", SH_GREEN, None)])
        else:
            self._emit([("text", ch, SH_RAINBOW[i % len(SH_RAINBOW)], None)
                        for i, ch in enumerate(cmd)])
            self._pictures(word)
            line = self._emit([])
            self.jobs.append([line, now, cmd, -1])
            self.tick(now)

    def _pictures(self, word: str) -> None:
        """Print the clip and the Danish word of each letter in word that
        has one, wrapping at the terminal's width."""
        line: list[tuple] = []
        used = 0
        for i, ch in enumerate(dict.fromkeys(word)):
            if ch not in SHELL_WORDS:
                continue
            clip, name = SHELL_WORDS[ch]
            item = [("clip", clip, None, None),
                    ("text", f" {name}  ", SH_RAINBOW[i % len(SH_RAINBOW)], None)]
            cells = sum(span_cells(sp) for sp in item)
            if line and used + cells > self.cols:
                self._emit(line)
                line, used = [], 0
            line += item
            used += cells
        if line:
            self._emit(line)

    def tick(self, now: float) -> None:
        """Advance the progress bars; a finished one says it is done."""
        for job in list(self.jobs):
            line, started, name, shown = job
            frac = min(1.0, (now - started) / self.JOB_SECS)
            # "installing NAME [BAR] 100%" in the terminal's width.
            prefix = "installing " if self.cols >= 40 else ""
            name = name[:max(1, self.cols - len(prefix) - 12)]
            cells = max(4, min(24, self.cols - len(prefix) - len(name) - 8))
            filled = int(frac * cells)
            if filled == shown:
                continue
            job[3] = filled
            if frac >= 1.0:
                done = " installed" if len(name) + 15 <= self.cols else ""
                line[:] = [("text", " OK ", SH_BG, SH_GREEN),
                           ("text", f" {name}{done}", SH_GREEN, None)]
                self.jobs.remove(job)
            else:
                bar = "#" * filled + "." * (cells - filled)
                line[:] = [("text", f"{prefix}{name} ", SH_FG, None),
                           ("text", f"[{bar}]", SH_FROST, None),
                           ("text", f" {int(frac * 100):3d}%", SH_YELLOW, None)]
            self.version += 1


def shell_layout(w: int, h: int, bar: int) -> dict:
    """The shell screen's rectangles, (x, y, w, h): the tab bar on top,
    the status bar at the bottom, and between them the terminal pane on
    the left and the picture and meter panes stacked on the right."""
    gap = max(4, h // 60)
    top, bottom = bar + gap, h - bar - gap
    term_w = int((w - 3 * gap) * 0.64)
    right_x = gap * 2 + term_w
    right_w = w - right_x - gap
    pic_h = int((bottom - top - gap) * 0.62)
    return {
        "tabs": (0, 0, w, bar),
        "status": (0, h - bar, w, bar),
        "term": (gap, top, term_w, bottom - top),
        "picture": (right_x, top, right_w, pic_h),
        "meter": (right_x, top + pic_h + gap, right_w, bottom - top - pic_h - gap),
    }


# ---------------------------------------------------------------------------
# PaPiRus e-ink HAT
# ---------------------------------------------------------------------------

# The Pi Supply PaPiRus ePaper HAT with the 2.7" panel, as the grown-up's
# controls. Its four buttons sit along the panel's top edge (y = 0); each
# entry is the button's BCM pin and the x of its centre on the panel,
# measured on a test board. Left to right with the buttons on top, the
# pins are 21, 20, 26 and 16.
PAPIRUS_BUTTONS = {
    "game": (21, 27),
    "theme": (20, 78),
    "vol-": (26, 128),
    "vol+": (16, 178),
}
PAPIRUS_LABELS = {"game": "Game", "theme": "Theme", "vol-": "Vol -", "vol+": "Vol +"}
PAPIRUS_TITLES = {"smash": "Smash", "counting": "Counting", "counting-30": "Counting to 30",
                  "alphabet": "Alphabet", "whack-a-mole": "Whack-a-mole",
                  "shell": "Shell"}
PAPIRUS_PRODUCT = "PaPiRus ePaper HAT"
PAPIRUS_FB_NAME = "repaperdrmfb"
PAPIRUS_CELL = (46, 34)
HAT_DIR = Path("/proc/device-tree/hat")
GRAPHICS_DIR = Path("/sys/class/graphics")
_INVERT = bytes(range(255, -1, -1))

# The jack's PCM level. start.sh sets VOLUME_MAX_DB at every start, and the
# volume buttons stay below it, so a toddler cannot make the box louder.
VOLUME_MAX_DB = -10
VOLUME_MIN_DB = -40
VOLUME_STEP_DB = 3
IP_SECONDS = 10.0


def step_volume(db: int, steps: int) -> int:
    """``db`` moved by ``steps`` volume steps, within the allowed range."""
    return max(VOLUME_MIN_DB, min(VOLUME_MAX_DB, db + steps * VOLUME_STEP_DB))


def set_jack_volume(db: int):
    """Set the 3.5 mm jack's PCM level, as start.sh does."""
    try:
        subprocess.run(["amixer", "-q", "-c", "Headphones", "sset", "PCM", "--", f"{db}dB"],
                       check=True, timeout=2)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"[papirus] amixer: {e}", flush=True)


def ip_address() -> str:
    """The address of the interface the default route uses; connecting a
    UDP socket picks the route without sending anything."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            return s.getsockname()[0]
    except OSError:
        return "no network"


def papirus_hat_present(hat_dir: Path | None = None) -> bool:
    """Whether the HAT EEPROM, as the firmware reads it, names a PaPiRus."""
    try:
        product = ((hat_dir or HAT_DIR) / "product").read_bytes()
    except OSError:
        return False
    return product.rstrip(b"\0").decode(errors="replace").startswith(PAPIRUS_PRODUCT)


def _papirus_font(size: int):
    return pygame.font.SysFont("freesansbold,dejavusans,sans", size, bold=True)


def papirus_frame(game_state: str, theme: str, volume_db: int, ip: str,
                  size: tuple[int, int]):
    """The panel's picture as a black-and-white pygame Surface: a label
    under each button, then the game, the theme, a volume bar and the IP
    address."""
    w, h = size
    black, white = (0, 0, 0), (255, 255, 255)
    surf = pygame.Surface(size)
    surf.fill(white)
    cw, ch = PAPIRUS_CELL
    small = _papirus_font(13)
    for name, (_pin, x) in PAPIRUS_BUTTONS.items():
        pygame.draw.rect(surf, black, (x - cw // 2, 2, cw, ch), 1)
        label = small.render(PAPIRUS_LABELS[name], False, black)
        surf.blit(label, label.get_rect(center=(x, 2 + ch // 2)))
    top = ch + 6
    pygame.draw.line(surf, black, (0, top), (w, top))
    title = _papirus_font(28).render(PAPIRUS_TITLES.get(game_state, game_state), False, black)
    surf.blit(title, title.get_rect(center=(w // 2, top + 22)))
    sub = small.render(f"Theme: {theme}", False, black)
    surf.blit(sub, sub.get_rect(center=(w // 2, top + 50)))
    levels = (VOLUME_MAX_DB - VOLUME_MIN_DB) // VOLUME_STEP_DB
    level = (volume_db - VOLUME_MIN_DB) // VOLUME_STEP_DB
    label = small.render("Vol", False, black)
    surf.blit(label, label.get_rect(midleft=(8, top + 78)))
    seg = (w - 56) // levels
    for i in range(levels):
        rect = (44 + i * seg, top + 70, seg - 3, 16)
        pygame.draw.rect(surf, black, rect, 0 if i < level else 1)
    addr = small.render(ip, False, black)
    surf.blit(addr, addr.get_rect(center=(w // 2, h - 12)))
    return surf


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


def framebuffer_bytes(surf, stride: int) -> bytes:
    """``surf`` as XRGB8888 rows of ``stride`` bytes. The picture is black
    and white, so the channel order does not matter. The repaper driver
    shows XRGB white as black on the PaPiRus 2.7" panel, so the picture is
    inverted to show as drawn."""
    w, h = surf.get_size()
    row = w * 4
    data = pygame.image.tobytes(surf, "RGBX").translate(_INVERT)
    if stride == row:
        return data
    pad = bytes(stride - row)
    return b"".join(data[y * row:(y + 1) * row] + pad for y in range(h))


class PapirusPanel:
    """The PaPiRus HAT's buttons and e-ink panel. Presses arrive on
    gpiozero's threads and are queued for the main loop. The panel is the
    framebuffer of the kernel's repaper driver, which kiosk-papirus.service
    loads at boot; one that appears after start is found within
    RETRY_SECONDS. show() renders a frame on the caller's thread and a
    writer thread puts it on the panel, because the driver's refresh takes
    1.4 to 1.9 s on a Pi 4 and would stall the game for that long; a frame
    that arrives during a refresh replaces any still waiting."""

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
        self._shown: tuple | None = None
        self._tried_at = 0.0
        self._ip, self._ip_at = "", -IP_SECONDS
        self.buttons_status = "ok"
        # The frame waiting for the writer thread, as (device, bytes).
        self._frame: tuple | None = None
        self._frame_lock = threading.Lock()
        self._wake = threading.Event()
        self._idle = threading.Event()
        self._idle.set()
        self._closing = False
        self._writer = threading.Thread(target=self._write_frames,
                                        name="papirus", daemon=True)
        self._writer.start()
        try:
            for name, (pin, _x) in PAPIRUS_BUTTONS.items():
                # The HAT pulls the button lines up and a press pulls them
                # low. On the test board presses did not register with the
                # Pi's pull-up enabled and did with its pull-down, so the
                # device is active-high and a press is a deactivation.
                button = gpiozero.DigitalInputDevice(pin, pull_up=False, bounce_time=0.05)
                button.when_deactivated = lambda name=name: self.presses.put(name)
                self._buttons.append(button)
        except Exception as e:  # no GPIO on this machine, or a pin is taken
            self._close_buttons()
            self.buttons_status = f"buttons unavailable ({type(e).__name__}: {e})"
        self._find_display()

    @property
    def status(self) -> str:
        display = f"{self.size[0]}x{self.size[1]}" if self.fb else "no display"
        return f"{display}, {self.buttons_status}"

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

    def show(self, game_state: str, theme: str, volume_db: int):
        if self.fb is None:
            if time.monotonic() - self._tried_at >= self.RETRY_SECONDS:
                self._find_display()
            if self.fb is None:
                return
        now = time.monotonic()
        if now - self._ip_at >= IP_SECONDS:
            self._ip, self._ip_at = ip_address(), now
        want = (game_state, theme, volume_db, self._ip)
        if want == self._shown:
            return
        frame = papirus_frame(game_state, theme, volume_db, self._ip, self.size)
        with self._frame_lock:
            self._frame = (self.fb, framebuffer_bytes(frame, self.stride))
            self._idle.clear()
        self._wake.set()
        self._shown = want

    def _write_frames(self):
        while True:
            self._wake.wait()
            self._wake.clear()
            if self._closing:
                return
            with self._frame_lock:
                job, self._frame = self._frame, None
            if job is not None:
                fb, data = job
                try:
                    with open(fb, "wb") as f:
                        f.write(data)
                        framebuffer_flush(f)
                except OSError as e:
                    print(f"[papirus] {fb}: {e}", flush=True)
                    if self.fb == fb:
                        self.fb, self._shown = None, None
            with self._frame_lock:
                if self._frame is None:
                    self._idle.set()

    def wait_idle(self, timeout: float = 5.0) -> bool:
        """Wait until the writer has put the last frame on the panel."""
        return self._idle.wait(timeout)

    def _close_buttons(self):
        for button in self._buttons:
            button.close()
        self._buttons.clear()

    def close(self):
        # The e-ink panel keeps its picture without power, so let the
        # last frame land first.
        self.wait_idle(3.0)
        self._closing = True
        self._wake.set()
        self._writer.join(timeout=1.0)
        self._close_buttons()


# ---------------------------------------------------------------------------
# Main app
# ---------------------------------------------------------------------------

class Smashbox:
    SUPERVISOR_WORD = "iddqd"
    CORNER_HOLD_SECONDS = 2.0
    CORNER_SIZE = 80  # pixels from the top-left corner

    # Substring matches for the Pi's 3.5 mm jack, which ALSA calls
    # "bcm2835 Headphones".
    JACK_HINTS = ("headphones",)

    @classmethod
    def _pick_audio_device(cls):
        """Enumerate playback devices and pick the 3.5 mm jack.
        SMASHBOX_AUDIO_DEVICE overrides the choice by name, for debugging
        or to force a specific device."""
        forced = os.environ.get("SMASHBOX_AUDIO_DEVICE")
        if forced:
            return forced
        if get_audio_device_names is None:
            return None
        try:
            names = get_audio_device_names(False)
        except pygame.error:
            return None
        if not names:
            return None
        print(f"[init] audio devices: {names}", flush=True)
        # None leaves SDL on its default device.
        for name in names:
            low = name.lower()
            if any(h in low for h in cls.JACK_HINTS):
                return name
        return None

    # Key → ordered list of (category, basename, clip-art index) for
    # round-robin cycling. Each press of a mapped key advances to the
    # next item and plays its sound + shows its sprite.
    #
    # Mnemonics are the Danish first letter of each item:
    #   fugl (bird), fløjte (flute), frø (frog), får (sheep)       → K_f
    #   guitar, gris (pig)                                          → K_g
    #   hund (dog)                                                  → K_h
    #   kat (cat), ko (cow), klaver (piano)                         → K_k
    #   perkussion                                                  → K_p
    #   saxofon                                                     → K_s
    #   tromme (drums)                                              → K_t
    #   ugle (owl)                                                  → K_u
    #   violin                                                      → K_v
    #   xylofon                                                     → K_x
    #
    # Items within a cycle are alphabetical by English name so the
    # rotation order is deterministic and easy to scan/edit.
    _KEY_CYCLES_TABLE = {
        "K_f": [
            ("animals",     "bird",  CLIP_BIRD),    # fugl
            ("instruments", "flute", CLIP_FLUTE),   # fløjte
            ("animals",     "frog",  CLIP_FROG),    # frø
            ("animals",     "sheep", CLIP_SHEEP),   # får
        ],
        "K_g": [
            ("instruments", "guitar", CLIP_GUITAR),
            ("animals",     "pig",    CLIP_PIG),    # gris
        ],
        "K_h": [
            ("animals", "dog", CLIP_DOG),           # hund
        ],
        "K_k": [
            ("animals",     "cat",   CLIP_CAT),     # kat
            ("animals",     "cow",   CLIP_COW),     # ko
            ("instruments", "piano", CLIP_PIANO),   # klaver
        ],
        "K_p": [
            ("instruments", "percussion", CLIP_PERCUSSION),
        ],
        "K_s": [
            ("instruments", "saxophone", CLIP_SAXOPHONE),
        ],
        "K_t": [
            ("instruments", "drums", CLIP_DRUMS),   # tromme
        ],
        "K_u": [
            ("animals", "owl", CLIP_OWL),           # ugle
        ],
        "K_v": [
            ("instruments", "violin", CLIP_VIOLIN),
        ],
        "K_x": [
            ("instruments", "xylophone-1", CLIP_XYLOPHONE),  # xylofon
            ("instruments", "xylophone-2", CLIP_XYLOPHONE),
        ],
    }

    # Digit-key → spoken Danish number basename. Files live under
    # ``sounds/counts/<basename>.{ogg,wav}``. The set is optional — if
    # files are missing the loader returns an empty dict and the kiosk
    # falls back to the piano-note default (and the existing
    # celebration chime in counting mode). Drop user-recorded voice
    # samples here and they're picked up automatically on next build.
    _COUNT_SAMPLES = (
        ("K_1", "et"),
        ("K_2", "to"),
        ("K_3", "tre"),
        ("K_4", "fire"),
        ("K_5", "fem"),
        ("K_6", "seks"),
        ("K_7", "syv"),
        ("K_8", "otte"),
        ("K_9", "ni"),
    )

    # Special non-printable keys → clip-art. These keys have no ASCII
    # letter to show, so the burst displays the clip-art alone. Pairs
    # the existing action sound (boom/chime/pop/slide/swoosh) with the
    # visual it already implies. The seven previously-unused primitives
    # (sun/heart/star/cloud/flower/snowflake/apple) are paired with
    # modifier keys so every keyboard key produces a distinct visual.
    _SPECIAL_CLIP_BY_KEY_NAME = {
        # Action keys with a paired sound.
        "K_SPACE":     CLIP_LIGHTNING,
        "K_RETURN":    CLIP_BELL,
        "K_KP_ENTER":  CLIP_BELL,
        "K_BACKSPACE": CLIP_BALLOON,
        "K_TAB":       CLIP_MUSIC,
        "K_UP":        CLIP_ARROW,
        "K_DOWN":      CLIP_ARROW,
        "K_LEFT":      CLIP_ARROW,
        "K_RIGHT":     CLIP_ARROW,
        # Modifier / nav keys — visual only (the sound stays the default
        # piano-by-smash-counter fallback). Mapping is arbitrary but
        # consistent so the toddler learns "shift → star always".
        "K_LSHIFT":    CLIP_STAR,
        "K_RSHIFT":    CLIP_STAR,
        "K_LCTRL":     CLIP_HEART,
        "K_RCTRL":     CLIP_HEART,
        "K_LALT":      CLIP_FLOWER,
        "K_RALT":      CLIP_FLOWER,
        "K_CAPSLOCK":  CLIP_SUN,
        "K_INSERT":    CLIP_SNOWFLAKE,
        "K_DELETE":    CLIP_CLOUD,
        "K_HOME":      CLIP_APPLE,
    }

    # Per-key base rotation for the spawned clipart sprite. Only the
    # arrow keys care; everything else picks up the burst()'s default
    # of 0° (plus the existing small random tilt jitter).
    _KEYED_ANGLE_BY_KEY_NAME = {
        "K_UP":    0.0,
        "K_RIGHT": 90.0,
        "K_DOWN":  180.0,
        "K_LEFT":  270.0,
    }

    @classmethod
    def _sounds_root(cls):
        """Where do the bundled audio assets live?

        - Kiosk image: ``/opt/smashbox/sounds`` (placed there by
          ``scripts/rpi_image_customize.py``).
        - Dev checkout: ``<repo>/assets/sounds`` relative to this
          script.
        - Env override: ``SMASHBOX_SOUNDS_DIR``.

        Returns the first path that exists, or None — caller decides
        whether the missing-assets case is fatal."""
        candidates = []
        override = os.environ.get("SMASHBOX_SOUNDS_DIR")
        if override:
            candidates.append(override)
        candidates.append("/opt/smashbox/sounds")
        script_dir = os.path.dirname(os.path.abspath(__file__))
        candidates.append(os.path.join(script_dir, "assets", "sounds"))
        for c in candidates:
            if os.path.isdir(c):
                return c
        return None

    def _load_samples_by_basename(self, category, basenames):
        """Look for ``<sounds_root>/<category>/<basename>.{ogg,wav}`` for
        each basename and load it as a ``Sound``. Returns a dict of
        ``{basename: Sound}`` for the ones that loaded. Missing files
        (or no sounds_root at all) produce a smaller dict — the caller
        leaves the synth fallback in place for those entries."""
        if not self.audio_ok:
            return {}
        root = self._sounds_root()
        if root is None:
            return {}
        loaded = {}
        for base in basenames:
            for ext in (".ogg", ".wav"):
                path = os.path.join(root, category, base + ext)
                if not os.path.isfile(path):
                    continue
                try:
                    loaded[base] = pygame.mixer.Sound(path)
                except pygame.error as e:
                    print(f"[init] sample load failed {path}: {e!r}",
                          flush=True)
                break  # first matching extension wins
        if loaded:
            print(f"[init] {category} samples loaded from {root}: "
                  f"{sorted(loaded.keys())}", flush=True)
        return loaded

    def __init__(self):
        # We may overwrite SAMPLE_RATE post-mixer-init to match whatever
        # the device negotiated (see "sync synth rate" below). Declared
        # at the top because Python forbids `global` after a read.
        global SAMPLE_RATE

        # ---- audio must be configured BEFORE pygame.init() -------------
        os.environ.setdefault("PULSE_LATENCY_MSEC", "20")
        os.environ.setdefault("SDL_AUDIO_DEVICE_APP_NAME", "smashbox")
        # 256-sample buffer ≈ 5.8ms floor at 44.1kHz, 5.3ms at 48kHz.
        # Earlier defaults of 64 / 128 gave lower latency on paper but
        # underran on Pi 4 + USB speakers under mixer load (24 channels),
        # producing periodic crackle. 256 is well below toddler-perceptible
        # latency and leaves the mixer thread real headroom.
        audio_buf = int(os.environ.get("SMASHBOX_AUDIO_BUFFER", "256"))

        # pre_init has to come before pygame.init() so the mixer doesn't
        # come up with pygame's defaults. We init pygame WITHOUT mixer
        # first to enumerate the audio devices, then mixer.init with a
        # chosen device. SDL_INIT_AUDIO is needed for enumeration.
        pygame.mixer.pre_init(SAMPLE_RATE, -16, 2, audio_buf)
        pygame.init()

        # Block events we never consume so pygame.event.get() doesn't pay
        # Python translation cost for them during a flooding KEYDOWN
        # burst. We DO consume MOUSEMOTION (corner-hold tracking), so
        # leave that allowed. We also leave TEXTINPUT and TEXTEDITING
        # allowed even though we never read them: on Bookworm's
        # pygame 2.1.x, KEYDOWN.unicode population can be coupled to
        # SDL's text-input state, and blocking those events has been
        # observed to leave .unicode empty — which would silently break
        # the "iddqd" supervisor-gate backdoor and the per-letter piano-note
        # mapping. Their queue cost is tiny (only fire when keys produce
        # text — same cadence as KEYDOWN), so it's not worth the risk.
        # Constants are looked up by name because not all exist across
        # pygame versions.
        _block = [getattr(pygame, _n, None) for _n in (
            "AUDIODEVICEADDED", "AUDIODEVICEREMOVED", "WINDOWEVENT",
            "JOYAXISMOTION", "JOYBALLMOTION", "JOYHATMOTION",
            "JOYBUTTONDOWN", "JOYBUTTONUP",
            "JOYDEVICEADDED", "JOYDEVICEREMOVED",
            "MULTIGESTURE", "FINGERMOTION", "FINGERUP",
            "DROPBEGIN", "DROPCOMPLETE", "DROPFILE", "DROPTEXT",
            "USEREVENT",
        )]
        _block = [_e for _e in _block if _e is not None]
        if _block:
            pygame.event.set_blocked(_block)

        device = self._pick_audio_device()
        try:
            # Force-reinit with our exact params + chosen device.
            pygame.mixer.quit()
            kwargs = dict(frequency=SAMPLE_RATE, size=-16, channels=2,
                          buffer=audio_buf)
            if device:
                kwargs["devicename"] = device
            try:
                pygame.mixer.init(**kwargs)
            except (pygame.error, TypeError) as e:
                # Either the named device failed to open (e.g. it got
                # unplugged between enumeration and now), or this pygame
                # build doesn't accept devicename. Fall back to default.
                if device:
                    print(f"[init] mixer.init(device={device!r}) failed "
                          f"({e!r}); falling back to default", flush=True)
                pygame.mixer.init(SAMPLE_RATE, -16, 2, audio_buf)
                device = None
            # 16 channels: at toddler mash rates (~3-5 keys/sec) with
            # ~0.3s sounds, max concurrent is ~5. 16 keeps 3× headroom
            # while halving per-callback mixer work vs. the old 24.
            pygame.mixer.set_num_channels(16)
            self.audio_ok = True
            # Sync the synth rate to whatever the mixer actually negotiated.
            # pygame.mixer.init's default allowedchanges permits frequency
            # change, so a device that does not take 44.1kHz gets its
            # native rate instead of our request. If we kept synthesizing at
            # 44.1kHz the mixer would either resample (CPU + softness) or
            # play the buffer faster than intended. Querying back and
            # rebuilding sounds at the actual rate avoids both.
            actual = pygame.mixer.get_init()
            if actual is not None and actual[0] != SAMPLE_RATE:
                print(f"[init] adjusting synth rate "
                      f"{SAMPLE_RATE} -> {actual[0]} (device native)",
                      flush=True)
                SAMPLE_RATE = actual[0]
            print(f"[init] audio: {pygame.mixer.get_init()} "
                  f"buf={audio_buf} samples "
                  f"(~{audio_buf*1000/SAMPLE_RATE:.1f}ms floor) "
                  f"device={device or 'default'}", flush=True)
        except pygame.error as e:
            print(f"[init] audio init failed: {e!r}", flush=True)
            self.audio_ok = False

        info = pygame.display.Info()
        phys = (info.current_w or 1280, info.current_h or 720)
        want_fullscreen = os.environ.get("SMASHBOX_WINDOWED", "0") == "0"
        # Cap the logical render resolution. At 4K (or anything above
        # the cap) the renderer uses 1080p internal coords and GPU-scales
        # to the actual panel — replaces the old SCALED flag.
        logical_h_cap = int(os.environ.get("SMASHBOX_LOGICAL_HEIGHT", "1080"))
        if want_fullscreen and phys[1] > logical_h_cap:
            aspect = phys[0] / phys[1]
            self.size = (int(logical_h_cap * aspect), logical_h_cap)
            scaled_used = True
        else:
            self.size = phys
            scaled_used = False

        print(f"[init] smashbox v{__version__}", flush=True)
        print(f"[init] pygame {pygame.version.ver}, "
              f"SDL {'.'.join(map(str, pygame.get_sdl_version()))}, "
              f"driver={pygame.display.get_driver()}", flush=True)
        print(f"[init] physical={phys} logical={self.size} "
              f"scaled={scaled_used} fullscreen={want_fullscreen}",
              flush=True)

        # GPU pipeline: Window + Renderer. Surfaces become Textures and
        # draws happen on the GPU rather than as CPU alpha blits.
        self.window = Window(
            f"Smashbox v{__version__}",
            size=phys,
            fullscreen_desktop=want_fullscreen,
        )
        try:
            self.renderer = Renderer(self.window, accelerated=1, vsync=False)
        except pygame.error:
            print("[init] hardware renderer unavailable, falling back",
                  flush=True)
            self.renderer = Renderer(self.window, accelerated=-1, vsync=False)
        self.renderer.logical_size = self.size
        self.fullscreen = want_fullscreen
        pygame.mouse.set_visible(False)

        self.font_big = pygame.font.SysFont(
            "freesansbold,dejavusans,sans", int(self.size[1] * 0.4), bold=True)
        self.font_hud = pygame.font.SysFont(
            "freesansbold,dejavusans,sans", int(self.size[1] * 0.045), bold=True)
        self.font_panel = pygame.font.SysFont(
            "freesansbold,dejavusans,sans", int(self.size[1] * 0.06), bold=True)
        # Counting mode's bottom-row digit strip — sized so 9 digits
        # read clearly at arm's length on the kiosk panel.
        self.font_count_row = pygame.font.SysFont(
            "freesansbold,dejavusans,sans", int(self.size[1] * 0.10), bold=True)
        # Counting to 30 shows three rows of ten, so smaller.
        self.font_count_grid = pygame.font.SysFont(
            "freesansbold,dejavusans,sans", int(self.size[1] * 0.065), bold=True)

        self.theme_idx = 0
        # Plain attribute (not a property) so hot-path reads in burst()
        # and spawn_ambient() skip the descriptor + dict lookup. Kept in
        # sync by cycle_theme().
        self.theme = THEMES[THEME_ORDER[self.theme_idx]]
        self.cast = THEME_CAST.get(THEME_ORDER[self.theme_idx])
        self.bg_tex_cache: dict = {}      # (theme_name) -> Texture

        self.particles: list[Particle] = []
        self.sprites: list[FloatingSprite] = []
        self.ambient: list[Particle] = []

        # Pre-render all clip-art to GPU textures at a size proportional
        # to the screen.
        clip_size = max(96, int(self.size[1] * 0.22))
        self.clip_textures: list[tuple] = []
        for b in CLIPART_BUILDERS:
            surf = b(clip_size)
            tex = Texture.from_surface(self.renderer, surf)
            self.clip_textures.append((tex, surf.get_width(),
                                       surf.get_height()))

        # Shape texture cache: each (shape, color, bucket) maps to a
        # (texture, w, h) tuple. Pre-warmed for every theme so the first
        # frame after a theme switch is free of any lazy upload cost.
        self.shape_textures: dict = {}
        prewarm_t0 = time.perf_counter()
        for theme in THEMES.values():
            for shape, color in itertools.product(
                    {*theme["shapes"], *AMBIENT_SHAPES[theme["ambient"]]},
                    theme["palette"]):
                for bucket in _SIZE_BUCKETS:
                    surf = _make_shape_sprite(shape, color, bucket)
                    tex = Texture.from_surface(self.renderer, surf)
                    self.shape_textures[(shape, color, bucket)] = (
                        tex, surf.get_width(), surf.get_height())
        print(f"[init] pre-warmed shape cache "
              f"({len(self.shape_textures)} textures in "
              f"{(time.perf_counter()-prewarm_t0)*1000:.0f}ms)", flush=True)

        # Letter texture cache: (char, color) -> (texture, w, h). A
        # toddler typing AAAAA used to upload five identical textures —
        # this dedupes them. FIFO-evicted at LETTER_CACHE_CAP so the GPU
        # memory footprint stays bounded.
        self._letter_tex_cache: "dict[tuple, tuple]" = {}

        # Pre-warm the cache for A-Z + 0-9 at one palette colour. On the
        # Pi 4 Cortex-A72, font.render at font_big size (~432px @ 1080p)
        # is ~20ms cold per glyph — without pre-warm, the first ~36
        # keypresses each show as a one-frame-late letter. ~700ms once at
        # init removes the first-mash stutter entirely. Only one colour
        # is pre-warmed because burst() picks a random palette colour;
        # subsequent (char, other_colour) pairs still miss, but the FONT
        # internals (glyph atlas) are warm by then, so those misses are
        # much cheaper than the first one.
        prewarm_t0 = time.perf_counter()
        warm_color = self.theme["palette"][0]
        for _ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789":
            self._letter_texture(_ch, warm_color)
        print(f"[init] pre-warmed letter cache "
              f"({len(self._letter_tex_cache)} glyphs in "
              f"{(time.perf_counter()-prewarm_t0)*1000:.0f}ms)", flush=True)

        # Corner-hold indicator cache. We snap `frac` to _CORNER_BUCKETS
        # discrete buckets so the texture only rebuilds when the visible
        # progress arc actually advances by one bucket (~15 Hz at 60 fps
        # for a 2-second hold). Replaces a per-frame Surface + upload.
        self._corner_tex = None
        self._corner_bucket = -1

        # Supervisor-panel text cache. The panel can be on-screen for many
        # seconds; without this, _draw_supervisor_panel does 9 font.render +
        # Texture.from_surface calls per frame = ~540/sec on a Pi 4.
        # Cache key is the tuple of lines, so any state change (mute,
        # mode, theme, smashed-reset, …) invalidates automatically.
        self._panel_cache_key: tuple | None = None
        self._panel_entries: list = []

        # ---- game mode --------------------------------------------------
        # Four modes cycled via [g] in the supervisor panel:
        #   "smash"        — free smash (default), no target.
        #   "whack-a-mole" — a single A–Z or 0–9 target appears; hit it
        #                    to clear and reveal the next one.
        #   "counting"     — digits 1–9 (Danish convention: no 0)
        #                    appear in order; hit each one in sequence.
        #                    After 9 comes a fanfare, then 0 starts over.
        #   "counting-30"  — the same up to 30; a two-digit number is
        #                    typed digit by digit.
        #   "alphabet"     — A to Z in order; after Z, A starts over.
        self.game_state = "smash"
        self.target = None                  # tuple describing the target
        self._target_text_cache_key = None
        self._target_text_tex = None
        self._target_text_size = (0, 0)
        self._target_celebrate_until = 0.0
        self._target_next_at = 0.0
        self._target_shake_until = 0.0     # gentle "no" shake on wrong input
        # When the current target was picked; a theme's mascot pops up
        # from then, or from the end of the celebration, whichever is later.
        self._target_picked_at = 0.0
        self.game_hits = 0
        # Counting games' state — the next number to hit. One past the
        # game's sequence is the "row complete, awaiting the reset key"
        # sentinel (see SEQUENCE_RESET and _handle_game_keypress).
        self._count_pos = 1
        # Digits typed so far toward a two-digit count target.
        self._number_typed = ""
        # Lazy-built textures for the bottom progress strip: keys are
        # (game, position, hit) → (Texture, w, h).
        self._count_row_textures: dict = {}
        # Big-celebration fanfare schedule (a counting game completed):
        # bursts and sounds queued at absolute timestamps and drained
        # by _tick_target so the fanfare unfolds over COUNT_FANFARE_SECS
        # instead of detonating all at once.
        self._count_fanfare_bursts: list = []
        self._count_fanfare_sounds: list = []
        # Mode banner cache (visible-mode label at top of screen).
        self._banner_text: str | None = None
        self._banner_tex = None
        self._banner_size = (0, 0)

        # ---- shell game -------------------------------------------------
        self.font_shell = pygame.font.SysFont(
            "dejavusansmono,freemono,monospace", int(self.size[1] * 0.038))
        self._shell_cell = self.font_shell.size("M")[0]
        self._shell_line_h = self.font_shell.get_linesize()
        self._shell_bar = self._shell_line_h + max(4, self.size[1] // 100)
        self._shell_rects = shell_layout(*self.size, self._shell_bar)
        term = self._shell_rects["term"]
        self.shell = Shell(cols=max(30, term[2] // self._shell_cell - 2))
        # Render caches: the frame around the panes (rebuilt each minute,
        # for the clock), the terminal's text (on each Shell change), the
        # picture pane's caption, and clip-art at line height.
        self._shell_chrome_key = None
        self._shell_chrome_tex = None
        self._shell_term_version = -1
        self._shell_term_tex = None
        self._shell_cursor = (0, 0)
        self._shell_caption_key = None
        self._shell_caption = (None, 0, 0)
        self._shell_clips: dict = {}
        # The meter pane's bars, bumped by key presses and falling back.
        self._shell_meter = [0.0] * 12
        self._shell_meter_at = time.monotonic()

        self.smashed = 0

        # Whack-a-mole target pool: built once after pygame.init() so the
        # K_a/K_0 constants are resolved. _pick_target used to rebuild
        # this 36-entry list every call — micro, but free to fix.
        self._wam_pool = (
            [("letter", c, pygame.K_a + i)
             for i, c in enumerate(self.GAME_LETTERS)]
            + [("digit", str(d), pygame.K_0 + d) for d in range(10)]
        )

        # Special-key clip mapping (modifier + action keys → sprite).
        # Animal/instrument clips live in the per-key cycles built
        # below; this dict is consulted only when a key has no cycle of
        # its own.
        self._special_clip = {
            getattr(pygame, name): idx
            for name, idx in self._SPECIAL_CLIP_BY_KEY_NAME.items()
            if hasattr(pygame, name)
        }
        # Per-key base rotation (currently just the four arrow keys).
        # Defaults to 0° via .get(key, 0.0) at the call site.
        self._keyed_angle = {
            getattr(pygame, name): angle
            for name, angle in self._KEYED_ANGLE_BY_KEY_NAME.items()
            if hasattr(pygame, name)
        }

        self.muted = False
        self.snd_piano: list = []
        self.snd_special: dict = {}
        self.snd_counts: dict = {}
        # Keyed sample name → the Sound a theme character plays on a hit.
        self.snd_cast: dict = {}
        # Per-key round-robin cycle: pygame_key → [(Sound, clip_idx), …].
        # Built below from _KEY_CYCLES_TABLE + the basename → Sound dict.
        self._key_cycles: "dict[int, list[tuple]]" = {}
        # Cycle counter, advances on each press of a cycled key.
        self._key_cycle_pos: "dict[int, int]" = {}
        if self.audio_ok:
            print("[init] building sound bank…", flush=True)
            self.snd_piano = [_make_piano(f) for f in DIATONIC]
            self.snd_special = {
                "boom":     _make_boom(),
                "chime":    _make_chime(),
                "pop":      _make_pop(),
                "boing":    _make_boing(),
                "nope":     _make_nope(),
                "swoosh_u": _make_swoosh(200, 1100),
                "swoosh_d": _make_swoosh(1100, 200),
                "swoosh_h": _make_swoosh(450, 800, 0.18),
                "slide":    _make_swoosh(300, 1500, 0.30),
            }
            # On-disk samples override these on a per-basename basis below.
            sounds_by_base = _make_keyed_fallbacks()
            # Sample overrides: if the kiosk image (or dev checkout)
            # ships real recordings under sounds/{animals,instruments}/
            # <name>.{ogg,wav}, replace the synthesised version with the
            # real thing. Falls back silently when the file isn't there,
            # so dev runs without assets/ keep working via the synth.
            animal_basenames = sorted({
                base for items in self._KEY_CYCLES_TABLE.values()
                for cat, base, _clip in items if cat == "animals"
            })
            instrument_basenames = sorted({
                base for items in self._KEY_CYCLES_TABLE.values()
                for cat, base, _clip in items if cat == "instruments"
            })
            sounds_by_base.update(self._load_samples_by_basename(
                "animals", animal_basenames))
            sounds_by_base.update(self._load_samples_by_basename(
                "instruments", instrument_basenames))

            # Compose the per-key cycle list. Each item is the (Sound,
            # clip_idx) pair to pick up on a given cycle step.
            for key_name, items in self._KEY_CYCLES_TABLE.items():
                key = getattr(pygame, key_name, None)
                if key is None:
                    continue
                cycle = []
                for _cat, base, clip in items:
                    snd = sounds_by_base.get(base)
                    if snd is not None:
                        cycle.append((snd, clip))
                if cycle:
                    self._key_cycles[key] = cycle

            self.snd_cast = {
                base: sounds_by_base[base]
                for cast in THEME_CAST.values()
                for _clip, base in cast["mascots"]
                if base in sounds_by_base
            }

            # Count words — keyed by digit, single sound, no cycle.
            count_basenames = [base for _, base in self._COUNT_SAMPLES]
            count_by_base = self._load_samples_by_basename(
                "counts", count_basenames)
            self.snd_counts = {
                getattr(pygame, name): count_by_base[base]
                for name, base in self._COUNT_SAMPLES
                if hasattr(pygame, name) and base in count_by_base
            }

            print("[init] sound bank ready "
                  f"(piano={len(self.snd_piano)}, "
                  f"special={len(self.snd_special)}, "
                  f"key-cycles={len(self._key_cycles)} "
                  f"covering {sum(len(c) for c in self._key_cycles.values())} items, "
                  f"counts={len(self.snd_counts)})", flush=True)

        self.supervisor_buffer = ""
        self.corner_held_since: float | None = None
        self.in_supervisor_panel = False
        self.running = True
        # Ignore supervisor-gate sequences in the first few seconds — protects
        # against phantom KEYDOWN events emitted at X startup or a wedged
        # key on a USB keyboard plugged into the Pi during boot.
        self.gate_grace_until = time.monotonic() + 5.0

        self.papirus_presses: queue.Queue[str] = queue.Queue()
        self.volume_db = VOLUME_MAX_DB
        self.papirus = None
        if papirus_hat_present():
            self.papirus = PapirusPanel(self.papirus_presses)
            print(f"[init] PaPiRus HAT: {self.papirus.status}", flush=True)

    # ------------------------------------------------------------------ theme

    def cycle_theme(self):
        self.set_theme((self.theme_idx + 1) % len(THEME_ORDER))

    def set_theme(self, idx: int):
        self.theme_idx = idx
        self.theme = THEMES[THEME_ORDER[self.theme_idx]]
        self.cast = THEME_CAST.get(THEME_ORDER[self.theme_idx])
        self.ambient.clear()

    def background_texture(self):
        key = THEME_ORDER[self.theme_idx]
        cached = self.bg_tex_cache.get(key)
        if cached is not None:
            return cached
        # Build the gradient on a CPU surface once, then upload to GPU.
        surf = pygame.Surface(self.size)
        top = self.theme["bg_top"]
        bot = self.theme["bg_bottom"]
        h = self.size[1]
        for y in range(h):
            t = y / max(1, h - 1)
            color = (int(top[0] + (bot[0] - top[0]) * t),
                     int(top[1] + (bot[1] - top[1]) * t),
                     int(top[2] + (bot[2] - top[2]) * t))
            pygame.draw.line(surf, color, (0, y), (self.size[0], y))
        tex = Texture.from_surface(self.renderer, surf)
        self.bg_tex_cache[key] = tex
        return tex

    # ---------------------------------------------------------------- effects

    MAX_PARTICLES = 60
    MAX_SPRITES = 20
    LETTER_CACHE_CAP = 96   # ~A-Z + 0-9 across 6 theme colours, comfortably

    def _letter_texture(self, char: str, color: tuple) -> tuple:
        """Return a cached (texture, w, h) for char rendered in color.
        Renders + uploads on cache miss; FIFO-evicts when over cap.
        Multiple live FloatingSprites can share one Texture — alpha is
        set per-draw, so cross-sprite races are impossible."""
        key = (char, color)
        entry = self._letter_tex_cache.get(key)
        if entry is not None:
            return entry
        if len(self._letter_tex_cache) >= self.LETTER_CACHE_CAP:
            # Python 3.7+ dicts preserve insertion order — pop the oldest.
            oldest = next(iter(self._letter_tex_cache))
            del self._letter_tex_cache[oldest]
        surf = self.font_big.render(char, True, color)
        tex = Texture.from_surface(self.renderer, surf)
        entry = (tex, surf.get_width(), surf.get_height())
        self._letter_tex_cache[key] = entry
        return entry

    def burst(self, x: float, y: float, char: str | None,
              *, clip_idx: int | None = None, angle: float = 0.0):
        """Spawn the burst of particles, the floating letter sprite (if
        char is set), and a clipart sprite (if clip_idx is set).

        Pairing rules (per the smash-mode design):
          * char and clip_idx are independent — pass either, both, or
            neither.
          * Letter/digit keys → caller passes char + (optional) clip_idx
            when the key has an animal/instrument association.
          * Special keys (Space, Enter, …) → caller passes only clip_idx;
            no letter sprite.
          * Mouse / touch / generic-pulse → caller passes neither; just
            the particle burst.
        No random clip-art is ever drawn — every visual is intentional."""
        theme = self.theme
        palette = theme["palette"]
        shapes = theme["shapes"]
        n = random.randint(4, 8)
        for _ in range(n):
            # Use a distinct name so we don't shadow the `angle`
            # parameter (which is the clipart base rotation — bug
            # observed before this rename: all arrow sprites read as
            # "upward" because this loop trashed the passed-in angle
            # with a random radians value that was later fed to
            # Texture.draw expecting degrees).
            theta = random.uniform(0, math.tau)
            speed = random.uniform(150, 520)
            color = random.choice(palette)
            size = random.randint(10, 20)
            life = random.uniform(0.6, 1.2)
            self.particles.append(Particle(
                x, y, math.cos(theta) * speed, math.sin(theta) * speed,
                life, color, size, random.choice(shapes),
            ))
        if char:
            color = random.choice(palette)
            tex, lw, lh = self._letter_texture(char, color)
            self.sprites.append(FloatingSprite(
                tex, lw, lh, x, y,
                life=2.0, angle=random.uniform(-18, 18)))
        # Clipart sprite: only when the caller forces a specific index.
        # No random fallback — every visual in smash mode is meaningful.
        # `angle` is the base rotation (used for the arrow keys so each
        # direction points the right way); a small random jitter rides
        # on top so consecutive presses don't look identical.
        if (self.clip_textures and clip_idx is not None
                and 0 <= clip_idx < len(self.clip_textures)):
            offset = self.size[1] * 0.10
            gx = x + random.uniform(-offset, offset)
            gy = y + random.uniform(-offset, offset)
            tex, w, h = self.clip_textures[clip_idx]
            self.sprites.append(FloatingSprite(
                tex, w, h, gx, gy, life=2.2,
                angle=angle + random.uniform(-15, 15)))

        # Bound total counts — older items get dropped if we go over.
        # In-place truncation (no list copy), matching the run-loop
        # compaction pattern.
        if len(self.particles) > self.MAX_PARTICLES:
            del self.particles[:-self.MAX_PARTICLES]
        if len(self.sprites) > self.MAX_SPRITES:
            del self.sprites[:-self.MAX_SPRITES]

        # Audio is dispatched separately by _play_for_event so we can pick
        # different timbres per key (piano / animal / bang / pop).

    def spawn_ambient(self, _dt):
        kind = self.theme.get("ambient", "none")
        if kind == "none":
            return
        # Maintain roughly a population proportional to screen size.
        # Ambient is always painted, every frame, so it directly costs frame
        # budget. Halving the populations frees ~10ms per frame on the Pi.
        target = 15 if kind == "stars" else 10
        while len(self.ambient) < target:
            x = random.uniform(0, self.size[0])
            shape = random.choice(AMBIENT_SHAPES[kind])
            if shape == "bubble":     # rising from the bottom
                y = self.size[1] + 10
                vy = random.uniform(-60, -30)
            elif shape == "fish":     # swimming
                y = random.uniform(0, self.size[1])
                vy = random.uniform(-15, 15)
            else:  # stars
                y = random.uniform(0, self.size[1])
                vy = random.uniform(-5, 5)
            color = random.choice(self.theme["palette"])
            life = random.uniform(6, 14)
            size = random.randint(4, 12)
            vx = random.uniform(-20, 20)
            self.ambient.append(Particle(x, y, vx, vy, life, color, size, shape))

    # ----------------------------------------------------------------- sound

    def _play(self, sound):
        if sound is None or not self.audio_ok or self.muted:
            return
        # Sound.play() finds a free channel and plays, returning None if
        # all 16 channels are busy (drop-on-overflow). Equivalent to the
        # old find_channel(False) + ch.play() two-step, minus a Python
        # call and a temporary.
        sound.play()

    def _play_for_keydown(self, event):
        """Play the sound for this key and return the clip_idx the
        caller should pair with it (or None for "no specific clip").

        Resolution order:
          1. Action keys (Space/Enter/Backspace/Tab/arrows) — hard-coded
             sound + matching clip from _special_clip.
          2. Cycled keys (animals + instruments, grouped by Danish first
             letter — see _KEY_CYCLES_TABLE) — advance the per-key cycle
             and play that item's sound + clip.
          3. Count words (digit keys 1..9) — single sound per digit; no
             clip (the digit char is drawn by burst as the letter sprite).
          4. Modifier keys (Shift/Ctrl/Alt/CapsLock/Insert/Delete/Home)
             — piano-note default sound + clip from _special_clip.
          5. Everything else — piano-note default, no clip."""
        k = event.key
        # 1. Action keys.
        if k == pygame.K_SPACE:
            self._play(self.snd_special.get("boom"))
            return self._special_clip.get(k)
        if k in (pygame.K_RETURN, pygame.K_KP_ENTER):
            self._play(self.snd_special.get("chime"))
            return self._special_clip.get(k)
        if k == pygame.K_BACKSPACE:
            self._play(self.snd_special.get("pop"))
            return self._special_clip.get(k)
        if k == pygame.K_TAB:
            self._play(self.snd_special.get("slide"))
            return self._special_clip.get(k)
        if k == pygame.K_UP:
            self._play(self.snd_special.get("swoosh_u"))
            return self._special_clip.get(k)
        if k == pygame.K_DOWN:
            self._play(self.snd_special.get("swoosh_d"))
            return self._special_clip.get(k)
        if k in (pygame.K_LEFT, pygame.K_RIGHT):
            self._play(self.snd_special.get("swoosh_h"))
            return self._special_clip.get(k)

        # 2. Round-robin cycled keys (animals + instruments, grouped by
        # Danish first letter). Each press advances by one item.
        cycle = self._key_cycles.get(k)
        if cycle:
            pos = self._key_cycle_pos.get(k, 0)
            snd, clip_idx = cycle[pos % len(cycle)]
            self._key_cycle_pos[k] = pos + 1
            self._play(snd)
            return clip_idx

        # 3. Count words.
        count_snd = self.snd_counts.get(k)
        if count_snd is not None:
            self._play(count_snd)
            return None

        # 4. Modifier keys (sprite-only, no sound override).
        mod_clip = self._special_clip.get(k)
        if mod_clip is not None:
            self._play_piano_default(event)
            return mod_clip

        # 5. Default piano voice.
        self._play_piano_default(event)
        return None

    def _play_piano_default(self, event):
        """Play the default piano-by-key fallback note. Same pitch for
        the same letter every time so the kid hears "I'm typing music"
        rather than random pitches."""
        if not self.snd_piano:
            return
        ch = (event.unicode or "").lower()
        if ch and ch.isalnum():
            idx = ord(ch) % len(self.snd_piano)
        else:
            idx = self.smashed % len(self.snd_piano)
        self._play(self.snd_piano[idx])

    # ------------------------------------------------------------------ input

    # Ctrl+<key> → the action, outside the supervisor panel.
    SHORTCUTS = {pygame.K_g: "toggle_game_mode", pygame.K_t: "cycle_theme"}
    # Number keys → position: Ctrl+1 starts the first game in GAME_STATES,
    # Shift+1 picks the first theme in THEME_ORDER.
    NUMBER_KEYS = {getattr(pygame, f"K_{n}"): n for n in range(1, 10)}

    def _handle_shortcut(self, event) -> bool:
        """Run the shortcut for a Ctrl or Shift chord; return whether the
        press was one."""
        n = self.NUMBER_KEYS.get(event.key)
        if event.mod & pygame.KMOD_CTRL:
            if n is not None and n <= len(self.GAME_STATES):
                self.set_game_mode(self.GAME_STATES[n - 1])
                return True
            action = self.SHORTCUTS.get(event.key)
            if action is not None:
                getattr(self, action)()
                return True
        elif event.mod & pygame.KMOD_SHIFT:
            if n is not None and n <= len(THEME_ORDER):
                self.set_theme(n - 1)
                return True
        return False

    def handle_event(self, event):
        now = time.monotonic()

        if self.in_supervisor_panel:
            self._handle_supervisor_event(event)
            return

        if event.type == pygame.KEYDOWN:
            # Block ESC/alt-F4 escapes — toddlers shouldn't be able to quit.
            if event.key in (pygame.K_ESCAPE, pygame.K_F4):
                self._feed_supervisor_buffer("")
                self._maybe_pulse()
                return

            # Grown-up shortcuts.
            if self._handle_shortcut(event):
                return

            # Track the secret "supervisor" word (works in any mode).
            self._feed_supervisor_buffer(event.unicode)

            if self.game_state == "shell":
                self._shell_key(event)
                return

            if self.game_state != "smash":
                # Game mode: only the correct next key gets a reaction.
                # During the post-hit celebration window, swallow input
                # silently so the celebration isn't interrupted.
                if now < self._target_next_at:
                    return
                if self._target_matches(event):
                    self._handle_game_keypress(event)
                    self.smashed += 1
                else:
                    self._number_typed = ""
                    self._trigger_nope()
                return

            # Letter / digit keys → show the character. Special non-
            # printable keys (Space, Enter, Backspace, Tab, arrows,
            # Shift, modifiers) → no letter — they get only the clip-art
            # returned by _play_for_keydown (or nothing if unmapped).
            uc = event.unicode
            if uc and uc.isprintable() and not uc.isspace():
                char = uc.upper()
            else:
                char = None
            x = random.uniform(self.size[0] * 0.1, self.size[0] * 0.9)
            y = random.uniform(self.size[1] * 0.2, self.size[1] * 0.85)
            # Play the sound first (so the cycle counter for keys with
            # multiple items advances exactly once per press); the
            # returned clip_idx is the visual that pairs with the sound
            # we just played. Arrow keys also pick up a base rotation.
            clip_idx = self._play_for_keydown(event)
            angle = self._keyed_angle.get(event.key, 0.0)
            self.burst(x, y, char, clip_idx=clip_idx, angle=angle)
            self.smashed += 1

        elif event.type == pygame.MOUSEBUTTONDOWN:
            x, y = event.pos
            in_corner = x < self.CORNER_SIZE and y < self.CORNER_SIZE
            if in_corner:
                self.corner_held_since = now
            if self.game_state != "smash":
                # Skip the smash reaction in game modes. Corner-hold
                # still arms the supervisor gate silently; everything else
                # gets the gentle nope.
                if not in_corner and self.game_state != "shell":
                    self._trigger_nope()
                return
            self.burst(x, y, None)
            # Mouse / touch: 1-in-8 chance of a "boing" surprise,
            # otherwise a random piano note.
            if random.random() < 0.12 and self.snd_special:
                self._play(self.snd_special.get("boing"))
            elif self.snd_piano:
                self._play(random.choice(self.snd_piano))
            self.smashed += 1

        elif event.type == pygame.MOUSEBUTTONUP:
            self.corner_held_since = None

        elif event.type == pygame.MOUSEMOTION:
            if (self.corner_held_since is not None and
                    (event.pos[0] >= self.CORNER_SIZE or
                     event.pos[1] >= self.CORNER_SIZE)):
                self.corner_held_since = None

        elif event.type == pygame.FINGERDOWN:
            x = event.x * self.size[0]
            y = event.y * self.size[1]
            in_corner = x < self.CORNER_SIZE and y < self.CORNER_SIZE
            if in_corner:
                self.corner_held_since = now
            if self.game_state != "smash":
                if not in_corner and self.game_state != "shell":
                    self._trigger_nope()
                return
            self.burst(x, y, None)
            if self.snd_piano:
                self._play(random.choice(self.snd_piano))
            self.smashed += 1

    def _feed_supervisor_buffer(self, ch: str):
        if time.monotonic() < self.gate_grace_until:
            return
        self.supervisor_buffer = (self.supervisor_buffer + ch.lower())[-len(self.SUPERVISOR_WORD):]
        if self.supervisor_buffer == self.SUPERVISOR_WORD:
            self.supervisor_buffer = ""
            self.open_supervisor_panel()

    def _maybe_pulse(self):
        # Visual hint that the key was received even though the action was
        # suppressed — a tiny burst at the center of the screen.
        self.burst(self.size[0] / 2, self.size[1] / 2, None)

    # ------------------------------------------------------------ supervisor gate

    def open_supervisor_panel(self):
        self.in_supervisor_panel = True
        self.corner_held_since = None
        pygame.mouse.set_visible(True)

    def close_supervisor_panel(self):
        self.in_supervisor_panel = False
        pygame.mouse.set_visible(False)

    def _handle_supervisor_event(self, event):
        if event.type != pygame.KEYDOWN:
            return
        if event.key == pygame.K_ESCAPE:
            self.close_supervisor_panel()
        elif event.key == pygame.K_q:
            self.running = False
        elif event.key == pygame.K_t:
            self.cycle_theme()
        elif event.key == pygame.K_m:
            self.muted = not self.muted
        elif event.key == pygame.K_f:
            self.toggle_fullscreen()
        elif event.key == pygame.K_r:
            self.smashed = 0
        elif event.key == pygame.K_g:
            self.toggle_game_mode()

    # Cycle order: smash (free play) → counting (gentle, ordered)
    # → alphabet → counting to 30 → whack-a-mole (harder, random).
    # The ordered games come first because they're the easier step up
    # from smash: a fixed sequence the toddler can master before facing
    # random targets.
    GAME_STATES = ("smash", "counting", "alphabet", "counting-30",
                   "whack-a-mole", "shell")

    def toggle_game_mode(self):
        # Cycle through GAME_STATES, back to smash after the last.
        idx = self.GAME_STATES.index(self.game_state)
        self.set_game_mode(self.GAME_STATES[(idx + 1) % len(self.GAME_STATES)])

    def set_game_mode(self, game: str):
        """Start game, from its beginning even when it is running."""
        self.game_state = game
        self.game_hits = 0
        self.target = None
        self._target_celebrate_until = 0.0
        self._target_next_at = 0.0
        # Invalidate the banner cache so the next render rebuilds it.
        self._banner_text = None
        if self.game_state in SEQUENCES:
            self._count_pos = 1
        if self.game_state not in ("smash", "shell"):
            self._pick_target()

    GAME_LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"

    def _pick_target(self):
        self._number_typed = ""
        self._target_picked_at = time.monotonic()
        if self.game_state in SEQUENCES:
            # The sequence in order. Once the row is complete
            # (_count_pos past the end), the target becomes the game's
            # reset key.
            seq = SEQUENCES[self.game_state]
            if self._count_pos > len(seq):
                item = SEQUENCE_RESET[self.game_state]
            else:
                item = seq[self._count_pos - 1]
            kind = "number" if item.isdigit() else "letter"
            self.target = (kind, item, None)
        else:
            # "whack-a-mole" pool = A–Z and 0–9 only. Clipart targets for
            # special keys were removed so the toddler always has a
            # printable character to match. Pool itself is built once in
            # __init__ (see _wam_pool).
            prev = self.target
            cand = random.choice(self._wam_pool)
            for _ in range(8):
                if cand != prev:
                    break
                cand = random.choice(self._wam_pool)
            self.target = cand
        self._target_celebrate_until = 0.0
        self._target_next_at = 0.0

    def _target_matches(self, event) -> bool:
        if self.target is None:
            return False
        kind = self.target[0]
        if kind == "letter":
            return (event.unicode or "").upper() == self.target[1]
        if kind == "digit":
            return (event.unicode or "") == self.target[1]
        if kind == "number":
            return count_press(self.target[1], self._number_typed,
                               event.unicode or "") is not None
        return False

    def _handle_game_keypress(self, event):
        """Run the celebration for a matched target press: triple burst
        around the centre, chime, hit counter, the matching keyed sound
        (animal / instrument / count word — if any), and (for the
        counting games) advance the counter.

        Caller (handle_event) is responsible for filtering — this is
        only invoked once it has confirmed the press matches the target
        and we're not still inside the previous celebration window."""
        # _target_matches() returned True for this event, so target is
        # not None. Asserted to document the invariant for type-checkers
        # (cheap; never trips in practice).
        assert self.target is not None
        if self.target[0] == "number":
            typed = count_press(self.target[1], self._number_typed, event.unicode)
            if typed != self.target[1]:
                # The first digit of a two-digit number: its own sound,
                # and the number waits for the next digit.
                self._number_typed = typed
                self._play_for_keydown(event)
                return
            self._number_typed = ""
        now = time.monotonic()
        cx, cy = self.size[0] / 2, self.size[1] / 2
        # Triple-burst celebration around the target.
        char_for_burst = self.target[1]
        # With a cast, the hit's character calls in place of the chime,
        # and in whack-a-mole flies off from its home.
        mascot = self._hit_mascot()
        fly = mascot[0] if mascot and self.game_state == "whack-a-mole" else None
        for dx, dy in ((-1, 0), (1, 0), (0, -1)):
            self.burst(cx + dx * self.size[0] * 0.08,
                       cy + dy * self.size[1] * 0.08,
                       char_for_burst, clip_idx=fly)
            fly = None
        call = self.snd_cast.get(mascot[1]) if mascot else None
        self._play(call or self.snd_special.get("chime"))
        # Layer the matched key's own sound on top of the chime — hitting
        # the "D" target in whack-a-mole also plays a dog bark, hitting
        # "1" in counting also plays "et" (once voice samples are
        # recorded), etc. Falls through to the piano fallback otherwise.
        self._play_for_keydown(event)
        self.game_hits += 1

        if self.game_state in SEQUENCES:
            seq = SEQUENCES[self.game_state]
            end = len(seq)
            if self._count_pos > end:
                # The press that brought us here was on the reset key
                # shown after a completed row. Start over; a reset key
                # that is the sequence's first item also counts as it.
                self._count_pos = 1
                if self.target[1] != seq[0]:
                    self._pick_target()
                    self._target_celebrate_until = now + 0.40
                    self._target_next_at = now + 0.40
                    return
            self._count_pos += 1
            if self._count_pos > end:
                # Row complete on the last number. Big fanfare;
                # _pick_target() past the end sets target = "0" so once the
                # celebration window ends the toddler sees "0" as the
                # next thing to hit (instead of an auto-reset).
                self._trigger_count_fanfare(now)
                self._pick_target()
                self._target_celebrate_until = now + self.COUNT_FANFARE_SECS
                self._target_next_at = now + self.COUNT_FANFARE_SECS
                return
        # Pick the next target NOW (not lazily on the next draw frame).
        # Otherwise: between _target_next_at elapsing and the next
        # _tick_target call, the OLD target is still matchable —
        # toddler mashes of a single digit have been observed jumping
        # 1→4 and 6→8 because consecutive KEYDOWNs landed in that gap
        # and re-matched the same target. _pick_target also clears the
        # celebration windows, so set those *after*.
        self._pick_target()
        self._target_celebrate_until = now + 0.40
        self._target_next_at = now + 0.40

    # Total length of the wrap-celebration window (seconds). Used by
    # both the fanfare scheduler and the post-9 input gate so they
    # stay in lockstep.
    COUNT_FANFARE_SECS = 4.0

    def _trigger_count_fanfare(self, now: float):
        """Queue the row-complete celebration: an initial radial salvo
        around the centre, ~24 scattered bursts spread across the full
        COUNT_FANFARE_SECS window, a layered chime+boom+pop opening
        chord, and a full ascending-then-descending piano run.
        Drained by _tick_target each frame so the fanfare unfolds in
        time rather than detonating all at once."""
        w, h = self.size
        self._count_fanfare_bursts.clear()
        self._count_fanfare_sounds.clear()
        cx, cy = w / 2.0, h / 2.0

        # 8 bursts in a ring around the centre at t=0 — instant "you
        # did it!" punctuation before the scattered confetti starts.
        ring_r = min(w, h) * 0.20
        for i in range(8):
            ang = (i / 8) * math.tau
            self._count_fanfare_bursts.append((
                now,
                cx + math.cos(ang) * ring_r,
                cy + math.sin(ang) * ring_r,
            ))
        # 24 scattered random bursts spread across the full window.
        for i in range(24):
            t = now + (i / 23) * self.COUNT_FANFARE_SECS
            bx = random.uniform(w * 0.08, w * 0.92)
            by = random.uniform(h * 0.15, h * 0.80)
            self._count_fanfare_bursts.append((t, bx, by))

        # Opening chord — chime + boom + pop layered now.
        self._play(self.snd_special.get("chime"))
        boom = self.snd_special.get("boom")
        pop = self.snd_special.get("pop")
        if boom is not None:
            self._count_fanfare_sounds.append((now + 0.02, boom))
        if pop is not None:
            self._count_fanfare_sounds.append((now + 0.18, pop))
        # Chime layers along the arc of the celebration.
        chime = self.snd_special.get("chime")
        if chime is not None:
            for t_off in (0.90, 1.80, 2.70, 3.50):
                self._count_fanfare_sounds.append((now + t_off, chime))
        # Diatonic scale up then back down for the rising-then-settling
        # cheer, spread across ~3.6 s.
        if self.snd_piano:
            n = len(self.snd_piano)
            seq = list(range(n)) + list(range(n - 2, -1, -1))
            for i, idx in enumerate(seq):
                t_off = 0.10 + i * (3.6 / max(1, len(seq) - 1))
                self._count_fanfare_sounds.append(
                    (now + t_off, self.snd_piano[idx]))

    def _trigger_nope(self):
        """Gentle 'no' feedback for wrong inputs in game modes — a short
        target shake plus a soft descending two-tone. Deliberately small
        so it nudges rather than scolds. Self-debounced so rapid wrong
        keys (e.g. a supervisor typing 'iddqd') don't stack."""
        now = time.monotonic()
        if now < self._target_shake_until:
            return
        self._target_shake_until = now + 0.30
        self._play(self.snd_special.get("nope"))

    def toggle_fullscreen(self):
        self.fullscreen = not self.fullscreen
        try:
            self.window.set_fullscreen(self.fullscreen)
        except (AttributeError, pygame.error):
            # Older pygame's Window API may not have set_fullscreen;
            # ignore — the user can quit + relaunch in the other mode.
            pass

    # ---------------------------------------------------------------- chaos

    def chaos_label(self) -> str:
        n = self.smashed
        if n < 10:
            return "Tiny chaos"
        if n < 50:
            return "Wiggly chaos"
        if n < 150:
            return "Bouncy chaos"
        if n < 400:
            return "Big chaos"
        return "LEGENDARY chaos"

    # ------------------------------------------------------------------ loop

    def _on_sigterm(self, _signum, _frame):
        self.running = False

    def run(self):
        # SDL turns SIGTERM into a QUIT event, which the loop ignores, so
        # a shutdown would wait for systemd to send SIGKILL.
        signal.signal(signal.SIGTERM, self._on_sigterm)
        clock = pygame.time.Clock()
        while self.running:
            dt = min(clock.tick(60) / 1000.0, 0.05)
            for event in pygame.event.get():
                if event.type == pygame.QUIT:
                    # Ignore: only the supervisor gate and SIGTERM quit.
                    continue
                self.handle_event(event)
            self.handle_papirus()

            self._tick_corner_hold()
            self.spawn_ambient(dt)

            # In-place compaction: update + filter in one walk, then
            # truncate. Avoids the per-frame list-comprehension allocation
            # when nothing died (the common case).
            xmax = self.size[0] + 50
            ymax = self.size[1] + 50
            w = 0
            for p in self.ambient:
                p.update(dt)
                if p.alive and -50 < p.x < xmax and -50 < p.y < ymax:
                    self.ambient[w] = p
                    w += 1
            del self.ambient[w:]

            w = 0
            for p in self.particles:
                p.update(dt)
                if p.alive:
                    self.particles[w] = p
                    w += 1
            del self.particles[w:]

            w = 0
            for s in self.sprites:
                s.update(dt)
                if s.alive:
                    self.sprites[w] = s
                    w += 1
            del self.sprites[w:]

            self.draw()
            self.renderer.present()

        if self.papirus is not None:
            self.papirus.close()
        pygame.quit()

    def handle_papirus(self):
        if self.papirus is None:
            return
        while True:
            try:
                name = self.papirus_presses.get_nowait()
            except queue.Empty:
                break
            print(f"[papirus] {name}", flush=True)
            if name == "game":
                self.toggle_game_mode()
            elif name == "theme":
                self.cycle_theme()
            else:
                volume_db = step_volume(self.volume_db, 1 if name == "vol+" else -1)
                if volume_db != self.volume_db:
                    self.volume_db = volume_db
                    set_jack_volume(volume_db)
        self.papirus.show(self.game_state, THEME_ORDER[self.theme_idx], self.volume_db)

    def _tick_corner_hold(self):
        if self.corner_held_since is None:
            return
        held = time.monotonic() - self.corner_held_since
        if held >= self.CORNER_HOLD_SECONDS:
            self.open_supervisor_panel()

    # ----------------------------------------------------------------- draw

    def draw(self):
        r = self.renderer
        # Clear is technically unnecessary because the background texture
        # covers the whole frame, but it's free and a defence against
        # texture corruption on driver hiccups.
        r.draw_color = (0, 0, 0, 255)
        r.clear()
        if self.game_state == "shell":
            self._draw_shell()
            self._draw_corner_indicator()
            if self.in_supervisor_panel:
                self._draw_supervisor_panel()
            return
        bg = self.background_texture()
        bg.draw(dstrect=(0, 0, self.size[0], self.size[1]))

        w, h = self.size
        margin = 60
        cache = self.shape_textures
        for p in self.ambient:
            if -margin < p.x < w + margin and -margin < p.y < h + margin:
                p.draw(r, cache)
        for p in self.particles:
            if -margin < p.x < w + margin and -margin < p.y < h + margin:
                p.draw(r, cache)
        for s in self.sprites:
            if -200 < s.x < w + 200 and -200 < s.y < h + 200:
                s.draw(r)

        if self.game_state != "smash":
            self._tick_target()
            self._draw_target()
            if self.game_state in SEQUENCES:
                self._draw_count_row()

        # The keys-smashed counter doubles as the smash-mode banner (see
        # _draw_mode_banner); counting / whack-a-mole intentionally hide
        # it so the game-mode label has the top-center spot to itself.
        self._draw_mode_banner()
        self._draw_corner_indicator()

        if self.in_supervisor_panel:
            self._draw_supervisor_panel()

    def _tick_target(self):
        # Per-frame game-mode hook. Normal post-hit transitions pick
        # eagerly in _handle_game_keypress; this method only drains
        # the scheduled fanfare bursts and sounds during the
        # row-complete window. There's no auto-reset — once the
        # fanfare ends, target stays at "0" and the toddler resets the
        # row by pressing 0 (handled in _handle_game_keypress).
        if (self.game_state not in SEQUENCES
                or self._count_pos <= len(SEQUENCES[self.game_state])):
            return
        now = time.monotonic()
        while (self._count_fanfare_bursts
               and now >= self._count_fanfare_bursts[0][0]):
            _, bx, by = self._count_fanfare_bursts.pop(0)
            clip = None
            if self.cast and random.random() < 0.5:
                clip = random.choice(self.cast["fanfare"])
            self.burst(bx, by, None, clip_idx=clip)
        while (self._count_fanfare_sounds
               and now >= self._count_fanfare_sounds[0][0]):
            _, snd = self._count_fanfare_sounds.pop(0)
            self._play(snd)

    def _ensure_target_text(self, text: str, typed: str = ""):
        """Render text-based targets (letters / digits) lazily into a
        cached Texture, with the digits already typed toward a number in
        the counting row's green. The cache key includes both, so a new
        target or a typed digit re-renders, but a still-active target
        doesn't."""
        key = (text, typed)
        if (self._target_text_cache_key == key
                and self._target_text_tex is not None):
            return
        self._target_text_cache_key = key
        if typed:
            done = self.font_big.render(typed, True, self._COUNT_ROW_GREEN)
            rest = self.font_big.render(text[len(typed):], True, (255, 255, 255))
            surf = pygame.Surface((done.get_width() + rest.get_width(),
                                   max(done.get_height(), rest.get_height())),
                                  pygame.SRCALPHA)
            surf.blit(done, (0, 0))
            surf.blit(rest, (done.get_width(), 0))
        else:
            surf = self.font_big.render(text, True, (255, 255, 255))
        self._target_text_tex = Texture.from_surface(self.renderer, surf)
        self._target_text_size = surf.get_size()

    def _mascot(self) -> tuple | None:
        """The (clip, sample) of the theme character for the current
        whack-a-mole target, or None when the theme has no characters."""
        if not self.cast:
            return None
        mascots = self.cast["mascots"]
        return mascots[self.game_hits % len(mascots)]

    def _hit_mascot(self) -> tuple | None:
        """The (clip, sample) of the character a hit on the current
        target brings: whack-a-mole's popped-up character, or the one
        that takes the hit item's place on a sequence game's strip."""
        if not self.cast:
            return None
        if self.game_state not in SEQUENCES:
            return self._mascot()
        mascots = self.cast["mascots"]
        pos = self._count_pos if self._count_pos <= len(SEQUENCES[self.game_state]) else 1
        return mascots[(pos - 1) % len(mascots)]

    # Seconds a mascot takes to pop up out of its home.
    MASCOT_POP_SECS = 0.35

    def _draw_mascot_home(self, now: float) -> None:
        """Whack-a-mole with a cast: the home (doghouse, puddle) below the
        target, and the mascot popping up in front of it with an
        overshoot once the target shows."""
        w, h = self.size
        hx, hy, hs = w // 2, int(h * 0.78), int(h * 0.34)
        tex, _w, _h = self.clip_textures[self.cast["home"]]
        # A FloatingSprite of the same clip leaves its fade on the
        # shared texture's alpha.
        tex.alpha = 255
        tex.draw(dstrect=(hx - hs // 2, hy - hs // 2, hs, hs))
        if now < self._target_celebrate_until:
            return
        shown = max(self._target_celebrate_until, self._target_picked_at)
        t = min(1.0, (now - shown) / self.MASCOT_POP_SECS)
        # Ease-out-back: grows past full size, then settles.
        scale = 1 + 2.7 * (t - 1) ** 3 + 1.7 * (t - 1) ** 2
        ms = int(h * 0.26 * scale)
        if ms <= 0:
            return
        tex, _w, _h = self.clip_textures[self._mascot()[0]]
        tex.alpha = 255
        my = int(h * 0.80)
        tex.draw(dstrect=(hx - ms // 2, my - ms // 2, ms, ms))

    def _draw_target(self):
        if self.target is None:
            return
        now = time.monotonic()
        cx, cy = self.size[0] // 2, self.size[1] // 2
        if self.cast and self.game_state == "whack-a-mole":
            self._draw_mascot_home(now)
            cy = int(self.size[1] * 0.38)
        # Hide the letter briefly so the celebration burst owns the
        # screen; the next target lands a few hundred ms later.
        if now < self._target_celebrate_until:
            return
        pulse = 1.0 + 0.05 * math.sin(now * 2.8)
        # Wrong-input "no" shake: ~9.5 Hz horizontal wobble (sin(now·60),
        # i.e. 60 rad/s), amplitude decays linearly to zero over the
        # 0.30s shake window. Capped at 2% of screen width — a head-
        # shake "nope", not an alarm.
        if now < self._target_shake_until:
            remaining = self._target_shake_until - now
            amp = (remaining / 0.30) * (self.size[0] * 0.02)
            cx += int(amp * math.sin(now * 60.0))
        self._ensure_target_text(self.target[1], self._number_typed)
        tex = self._target_text_tex
        w, h = self._target_text_size
        if tex is None:
            return
        dw, dh = int(w * pulse), int(h * pulse)
        # Drop shadow, then bright character on top.
        tex.alpha = 110
        tex.draw(dstrect=(
            cx - dw // 2 + max(3, dw // 60),
            cy - dh // 2 + max(3, dh // 60), dw, dh))
        tex.alpha = 255
        tex.draw(dstrect=(cx - dw // 2, cy - dh // 2, dw, dh))

    # Counting-row palette: dim gray for "not yet hit", bright lime
    # for "hit". Picked for clear contrast at toddler-eye distance.
    _COUNT_ROW_GRAY  = (110, 110, 120)
    _COUNT_ROW_GREEN = (90, 220, 110)

    def _draw_count_row(self):
        """Bottom-of-screen progress strip, laid out by count_row_layout:
        1..9 in one row, longer sequences in rows of ten. Each item is
        gray until it has been hit, green afterwards. During the wrap
        fanfare (_count_pos past the end) all read green with a gentle
        pulse so the toddler sees the whole strip 'light up' before the
        reset."""
        seq = SEQUENCES[self.game_state]
        end = len(seq)
        font = self.font_count_row if end <= COUNT_ROW_LEN else self.font_count_grid
        w, h = self.size
        all_hit = self._count_pos > end
        now = time.monotonic()
        # With a cast, each item hit is replaced on the strip by one of
        # its characters.
        mascots = self.cast["mascots"] if self.cast else ()
        mascot_size = int(font.get_height() * 1.3)
        for n, cx, cy in count_row_layout(end, w, h):
            hit = all_hit or n < self._count_pos
            # Per-item phase offset so the strip "ripples" rather than
            # all pulsing in unison.
            pulse = 1.0 + 0.10 * math.sin(now * 6.0 + n * 0.7) if all_hit else 1.0
            if hit and mascots:
                tex, _w, _h = self.clip_textures[mascots[(n - 1) % len(mascots)][0]]
                tex.alpha = 255  # undo a faded FloatingSprite of the clip
                tw = th = mascot_size
            else:
                key = (self.game_state, n, hit)
                entry = self._count_row_textures.get(key)
                if entry is None:
                    color = self._COUNT_ROW_GREEN if hit else self._COUNT_ROW_GRAY
                    surf = font.render(seq[n - 1], True, color)
                    entry = (Texture.from_surface(self.renderer, surf),
                             surf.get_width(), surf.get_height())
                    self._count_row_textures[key] = entry
                tex, tw, th = entry
            dw, dh = int(tw * pulse), int(th * pulse)
            tex.draw(dstrect=(cx - dw // 2, cy - dh // 2, dw, dh))

    # Per-mode colours used by the frame border (and the text pill
    # in the two non-smash modes). Calm, desaturated mid-tones — all
    # in the same value range so no mode shouts louder than another;
    # the hue alone tells them apart.
    MODE_COLORS = {
        "smash":        (110, 170, 130),    # soft sage green
        "counting":     (210, 165, 110),    # soft amber
        "counting-30":  (200, 130, 150),    # soft rose
        "alphabet":     (165, 140, 200),    # soft lavender
        "whack-a-mole": (120, 150, 195),    # soft slate blue
        "shell":        SH_FROST,
    }

    # ------------------------------------------------------------- shell

    def _shell_key(self, event) -> None:
        now = time.monotonic()
        if event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
            self.shell.enter(now)
        elif event.key == pygame.K_BACKSPACE:
            self.shell.backspace()
        else:
            self.shell.type(event.unicode or "", now)
        if event.unicode:
            n = len(self._shell_meter)
            i = ord(event.unicode[0]) % n
            for j, bump in ((i - 1, 0.5), (i, 1.0), ((i + 1) % n, 0.5)):
                self._shell_meter[j] = max(self._shell_meter[j], bump)
        self._play_for_keydown(event)
        self.smashed += 1

    def _shell_clip(self, idx: int) -> "pygame.Surface":
        surf = self._shell_clips.get(idx)
        if surf is None:
            surf = CLIPART_BUILDERS[idx](self._shell_line_h)
            self._shell_clips[idx] = surf
        return surf

    def _shell_spans(self, surf, spans, x: int, y: int) -> int:
        """Draw a shell line's spans onto surf from (x, y); return the x
        where the line ends."""
        cell, lh = self._shell_cell, self._shell_line_h
        for kind, value, fg, bg in spans:
            wdt = span_cells((kind, value)) * cell
            if bg is not None:
                pygame.draw.rect(surf, bg, (x, y, wdt, lh))
            if kind == "text":
                if value:
                    surf.blit(self.font_shell.render(value, True, fg), (x, y))
            elif kind == "arrow":
                pygame.draw.polygon(surf, fg, [(x, y), (x + wdt, y + lh // 2),
                                               (x, y + lh - 1)])
            elif kind == "arrow-left":
                pygame.draw.polygon(surf, fg, [(x + wdt, y), (x, y + lh // 2),
                                               (x + wdt, y + lh - 1)])
            else:
                img = self._shell_clip(value)
                surf.blit(img, (x + (wdt - img.get_width()) // 2, y))
            x += wdt
        return x

    def _shell_chrome(self, clock: str):
        """The frame around the panes: tab bar, status bar, pane borders
        and titles, as one texture."""
        if self._shell_chrome_key == clock:
            return self._shell_chrome_tex
        w, h = self.size
        rects = self._shell_rects
        cell, lh, bar = self._shell_cell, self._shell_line_h, self._shell_bar
        surf = pygame.Surface((w, h))
        surf.fill(SH_BG)
        bar_bg = (36, 41, 51)
        ty = (bar - lh) // 2
        for name in ("tabs", "status"):
            pygame.draw.rect(surf, bar_bg, rects[name])
        self._shell_spans(surf, [
            ("text", " smashbox ", SH_BG, SH_FROST),
            ("arrow", None, SH_FROST, SH_GREEN),
            ("text", " 1 shell ", SH_BG, SH_GREEN),
            ("arrow", None, SH_GREEN, SH_DIM),
            ("text", " 2 fun ", SH_FG, SH_DIM),
            ("arrow", None, SH_DIM, bar_bg),
        ], 0, ty)
        right = [("arrow-left", None, SH_PANEL, bar_bg),
                 ("text", f" {clock} ", SH_FG, SH_PANEL)]
        self._shell_spans(surf, right,
                          w - sum(span_cells(sp) for sp in right) * cell, ty)
        status = [("text", " TYPE ", SH_BG, SH_YELLOW),
                  ("arrow", None, SH_YELLOW, bar_bg),
                  ("text", " ", SH_FG, None)]
        for key, what in (("Enter", "run"),
                          (f"Ctrl+1..{len(self.GAME_STATES)}", "game"),
                          (f"Shift+1..{len(THEME_ORDER)}", "theme")):
            status += [("text", f" {key} ", SH_BG, SH_FROST),
                       ("text", f" {what}  ", SH_FG, None)]
        self._shell_spans(surf, status, 0, h - bar + ty)
        for name, title, color in (("term", " ~ shell ", SH_GREEN),
                                   ("picture", " picture ", SH_DIM),
                                   ("meter", " keys ", SH_DIM)):
            pygame.draw.rect(surf, color, rects[name], width=2,
                             border_radius=cell)
            x, y = rects[name][0] + cell, rects[name][1] - lh // 2
            self._shell_spans(surf, [("text", title, color, SH_BG)], x, y)
        self._shell_chrome_key = clock
        self._shell_chrome_tex = Texture.from_surface(self.renderer, surf)
        return self._shell_chrome_tex

    def _shell_term(self):
        """The terminal pane's text as a texture: the last lines that fit
        and the prompt with what is being typed; also sets the cursor's
        position in it."""
        if self._shell_term_version == self.shell.version:
            return self._shell_term_tex
        cell, lh = self._shell_cell, self._shell_line_h
        _x, _y, tw, th = self._shell_rects["term"]
        iw, ih = tw - 2 * cell, th - lh
        rows = max(1, ih // lh)
        lines = self.shell.lines[-(rows - 1):] if rows > 1 else []
        lines = [*lines, [*SHELL_PROMPT, ("text", self.shell.input, SH_FG, None)]]
        surf = pygame.Surface((iw, ih), pygame.SRCALPHA)
        y = 0
        for spans in lines:
            end = self._shell_spans(surf, spans, 0, y)
            y += lh
        self._shell_cursor = (end, y - lh)
        self._shell_term_version = self.shell.version
        self._shell_term_tex = Texture.from_surface(self.renderer, surf)
        return self._shell_term_tex

    def _draw_shell(self) -> None:
        r = self.renderer
        now = time.monotonic()
        self.shell.tick(now)
        cell, lh = self._shell_cell, self._shell_line_h
        w, h = self.size
        self._shell_chrome(time.strftime("%H:%M")).draw(dstrect=(0, 0, w, h))

        # Terminal pane, with a blinking block cursor.
        tx, ty, _tw, _th = self._shell_rects["term"]
        tex = self._shell_term()
        ox, oy = tx + cell, ty + lh // 2
        tex.draw(dstrect=(ox, oy, tex.width, tex.height))
        if int(now * 2) % 2 == 0:
            cx, cy = self._shell_cursor
            r.draw_color = (*SH_FG, 255)
            r.fill_rect((ox + cx, oy + cy, cell, lh))

        # Picture pane: the last letter's clip-art and Danish word, or the
        # letter itself.
        px, py, pw, ph = self._shell_rects["picture"]
        last = self.shell.last
        if last:
            size = int(min(pw, ph) * 0.70)
            entry = SHELL_WORDS.get(last.lower())
            if entry:
                tex, _w, _h = self.clip_textures[entry[0]]
                tex.alpha = 255
            else:
                tex, _w, _h = self._letter_texture(last.upper(), SH_FROST)
            pic_w = size if entry else int(size * _w / max(1, _h))
            tex.draw(dstrect=(px + (pw - pic_w) // 2, py + lh,
                              pic_w, size))
            if self._shell_caption_key != last:
                word = entry[1] if entry else last
                surf = self.font_panel.render(word, True, SH_YELLOW)
                self._shell_caption_key = last
                self._shell_caption = (Texture.from_surface(self.renderer, surf),
                                       surf.get_width(), surf.get_height())
            cap, cw, ch = self._shell_caption
            cap.draw(dstrect=(px + (pw - cw) // 2, py + ph - ch - lh // 2, cw, ch))

        # Meter pane: one bar per slot, bumped by key presses.
        mx, my, mw, mh = self._shell_rects["meter"]
        dt = now - self._shell_meter_at
        self._shell_meter_at = now
        fall = math.exp(-dt * 1.8)
        n = len(self._shell_meter)
        slot = (mw - 2 * cell) / n
        base = my + mh - lh // 2
        top = my + lh
        for i, level in enumerate(self._shell_meter):
            self._shell_meter[i] = level * fall
            bh = max(2, int((base - top) * level))
            r.draw_color = (*SH_RAINBOW[i % len(SH_RAINBOW)], 255)
            r.fill_rect((int(mx + cell + i * slot + slot * 0.15), base - bh,
                         max(2, int(slot * 0.7)), bh))

    def _draw_mode_banner(self):
        bg = self.MODE_COLORS[self.game_state]
        # 6-px frame border around the entire viewport in every mode
        # so a glance at the screen identifies what game is running.
        border = 6
        w, h = self.size
        self.renderer.draw_color = (*bg, 255)
        self.renderer.fill_rect((0, 0, w, border))
        self.renderer.fill_rect((0, h - border, w, border))
        self.renderer.fill_rect((0, 0, border, h))
        self.renderer.fill_rect((w - border, 0, border, h))

        # Build the displayed text (cached against itself to avoid a
        # font.render on every frame). Smash uses the keys-smashed
        # counter as its banner — there's no game progression to show,
        # so we surface the chaos-meter instead.
        if self.game_state == "smash":
            text = f"SMASH  ·  {self.smashed}   {self.chaos_label()}"
        elif self.game_state == "whack-a-mole":
            text = f"WHACK-A-MOLE  ·  hits: {self.game_hits}"
        else:  # sequence games
            end = len(SEQUENCES[self.game_state])
            name = "ALPHABET" if self.game_state == "alphabet" else "COUNTING"
            text = f"{name}  ·  {min(self._count_pos, end)}/{end}"
        if text != self._banner_text:
            self._banner_text = text
            surf = self.font_hud.render(text, True, (255, 255, 255))
            self._banner_tex = Texture.from_surface(self.renderer, surf)
            self._banner_size = surf.get_size()

        bw, bh = self._banner_size
        pad_x, pad_y = int(bh * 0.6), int(bh * 0.35)
        box_w, box_h = bw + pad_x * 2, bh + pad_y * 2
        box_x = self.size[0] // 2 - box_w // 2
        box_y = int(self.size[1] * 0.025)

        # Solid coloured pill behind the text. Drawn with alpha 230 so
        # busy backgrounds still tint through subtly.
        self.renderer.draw_color = (*bg, 230)
        self.renderer.fill_rect((box_x, box_y, box_w, box_h))
        # Thin lighter outline so the pill reads as "a thing", not just
        # background discolouration.
        outline = tuple(min(255, c + 60) for c in bg)
        self.renderer.draw_color = (*outline, 255)
        self.renderer.draw_rect((box_x, box_y, box_w, box_h))
        # Centered text.
        if self._banner_tex is not None:
            self._banner_tex.draw(
                dstrect=(box_x + pad_x, box_y + pad_y, bw, bh))

    _CORNER_BUCKETS = 30   # ≈15 Hz visual update at 60 fps for a 2s hold

    def _draw_corner_indicator(self):
        if self.corner_held_since is None:
            return
        held = time.monotonic() - self.corner_held_since
        frac = min(1.0, held / self.CORNER_HOLD_SECONDS)
        bucket = int(frac * self._CORNER_BUCKETS)
        radius = int(self.CORNER_SIZE * 0.7)
        # Snap to discrete buckets so we only rebuild when the arc has
        # advanced enough to be visible. Cuts texture uploads ~4×.
        if bucket != self._corner_bucket or self._corner_tex is None:
            self._corner_bucket = bucket
            snapped = bucket / self._CORNER_BUCKETS
            surf = pygame.Surface((radius * 2, radius * 2), pygame.SRCALPHA)
            pygame.draw.circle(surf, (255, 255, 255, 60),
                               (radius, radius), radius)
            if snapped > 0.02:
                end_angle = -math.pi / 2 + snapped * math.tau
                pygame.draw.arc(surf, (255, 255, 255, 230),
                                surf.get_rect(),
                                -math.pi / 2, end_angle, width=6)
            self._corner_tex = Texture.from_surface(self.renderer, surf)
        self._corner_tex.draw(dstrect=(10, 10, radius * 2, radius * 2))

    def _draw_supervisor_panel(self):
        # Translucent backdrop via the renderer's primitive fill.
        self.renderer.draw_color = (0, 0, 0, 180)
        self.renderer.fill_rect((0, 0, self.size[0], self.size[1]))

        if self.game_state == "smash":
            game_line = "Mode:    smash (free play)   [g]"
        elif self.game_state == "shell":
            game_line = f"Mode:    shell ({len(self.shell.lines)} lines)   [g]"
        elif self.game_state == "whack-a-mole":
            game_line = f"Mode:    whack-a-mole  ({self.game_hits} hits)   [g]"
        else:  # sequence games
            end = len(SEQUENCES[self.game_state])
            game_line = (f"Mode:    {self.game_state} "
                         f"({min(self._count_pos, end)}/{end})   [g]")
        lines = (
            f"Supervisor panel   ·   v{__version__}",
            "",
            f"Theme:   {THEME_ORDER[self.theme_idx]}   [t]",
            f"Sound:   {'muted' if self.muted else 'on'}   [m]",
            f"Window:  {'fullscreen' if self.fullscreen else 'windowed'}   [f]",
            game_line,
            f"Smashed: {self.smashed}   [r] reset",
            "",
            "[esc] resume      [q] quit",
        )
        # Cache miss only when the displayed content actually changed.
        if lines != self._panel_cache_key:
            self._panel_cache_key = lines
            entries = []
            for i, line in enumerate(lines):
                font = self.font_panel if i == 0 else self.font_hud
                row_h = font.get_height()
                if not line:
                    entries.append((None, 0, 0, row_h))
                    continue
                color = (255, 255, 255) if i == 0 else (230, 230, 240)
                surf = font.render(line, True, color)
                tex = Texture.from_surface(self.renderer, surf)
                w, h = surf.get_size()
                entries.append((tex, w, h, row_h))
            self._panel_entries = entries

        y = int(self.size[1] * 0.18)
        x_center = self.size[0] // 2
        for tex, w, h, row_h in self._panel_entries:
            if tex is not None:
                tex.draw(dstrect=(x_center - w // 2, y - h // 2, w, h))
            y += int(row_h * 1.3)


def main():
    import time
    import traceback
    # `--version` is handled at import time (above the pygame imports)
    # so it works without a working SDL stack.
    try:
        Smashbox().run()
        return 0
    except KeyboardInterrupt:
        return 0
    except BaseException:
        # On a kiosk, X is hiding tty1 until xinit tears it down — anything
        # we print here only shows up on screen *after* xinit exits, via
        # the .bash_profile log-tail-on-exit path. Still write the full
        # traceback so the operator has something to work with.
        traceback.print_exc()
        # Keep the process alive briefly so a tail -f on the log catches it
        # before xinit decides to respawn (the .bash_profile sleep covers
        # this too, but belt and suspenders).
        try:
            time.sleep(5)
        except Exception:
            pass
        return 1
    finally:
        try:
            pygame.quit()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
