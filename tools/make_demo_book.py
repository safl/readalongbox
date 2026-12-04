#!/usr/bin/env python3
# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: BSD-3-Clause

"""Write a synthetic tape-side recording, its chime and numbered page images.

The real books are recordings that cannot go in the repository, so this
stands in for one: tones in the speech band for narration, tape hiss, and
a bell-like chime at each page turn. ``make demo`` feeds the output to
readalongbox_import.py to build ``books/demo``.

    make_demo_book.py OUTDIR
"""

from __future__ import annotations

import sys
import wave
from pathlib import Path

import numpy as np

CHIME_SECONDS = 0.9
DEMO_TURNS = (6.0, 13.5, 21.0, 28.25)
DEMO_SECONDS = 34.0


def synth_chime(sr: int) -> np.ndarray:
    t = np.arange(int(CHIME_SECONDS * sr)) / sr
    tone = sum(a * np.sin(2 * np.pi * f * t)
               for f, a in ((1318.5, 1.0), (1975.5, 0.6), (2637.0, 0.4), (3951.0, 0.2)))
    return (0.5 * tone * np.exp(-4.0 * t)).astype(np.float32)


def synth_recording(sr: int, turns=DEMO_TURNS, seconds=DEMO_SECONDS, seed=1,
                    chime_gain=1.0) -> np.ndarray:
    """Narration-like tone bursts between 120 and 900 Hz over tape hiss,
    with the chime starting at each time in ``turns``."""
    rng = np.random.default_rng(seed)
    n = int(seconds * sr)
    x = 0.01 * rng.standard_normal(n).astype(np.float32)
    pos = 0
    while pos < n:
        length = int(rng.uniform(0.08, 0.35) * sr)
        t = np.arange(min(length, n - pos)) / sr
        f0 = rng.uniform(120, 300)
        burst = sum(np.sin(2 * np.pi * f0 * h * t) / h for h in (1, 2, 3))
        x[pos:pos + len(t)] += 0.2 * burst * np.hanning(len(t))
        pos += length + int(rng.uniform(0.02, 0.3) * sr)
    chime = synth_chime(sr) * chime_gain
    for at in turns:
        i = int(at * sr)
        seg = x[i:i + len(chime)]
        seg += chime[:len(seg)]
    return np.clip(x, -1.0, 1.0)


def write_wav(path: Path, x: np.ndarray, sr: int):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((x * 32767).astype("<i2").tobytes())


def write_pages(directory: Path, count: int):
    import os
    os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
    import pygame
    pygame.font.init()
    font = pygame.font.SysFont("dejavusans,freesans,sans", 400, bold=True)
    directory.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        surf = pygame.Surface((1200, 1600))
        color = pygame.Color(0)
        color.hsva = (i * 360 // count, 40, 85, 100)
        surf.fill(color)
        text = font.render(str(i + 1), True, (30, 30, 50))
        surf.blit(text, text.get_rect(center=(600, 800)))
        pygame.image.save(surf, str(directory / f"scan-{i + 1}.png"))


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    out = Path(argv[0])
    out.mkdir(parents=True, exist_ok=True)
    sr = 44100
    write_wav(out / "side-a.wav", synth_recording(sr), sr)
    write_pages(out / "scans", len(DEMO_TURNS) + 1)
    print(f"wrote {out}/side-a.wav, chime at {DEMO_TURNS[0]} s, "
          f"{len(DEMO_TURNS) + 1} pages in {out}/scans")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
