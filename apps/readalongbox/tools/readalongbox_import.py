#!/usr/bin/env python3
# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: BSD-3-Clause

"""Turn a digitized tape into a readalongbox book directory.

The page-turn chime is the same recording each time it sounds on a tape,
so one copy of it, cut from the recording with ``chime``, finds the rest:
``book`` transcodes the recording to Ogg Vorbis, cutting where the player
was stopped before and after the side, correlates the chime's spectrogram
against the result, writes the onset of each match as a page turn, scales
any page scans to 1080 lines, and checks the result loads.
``audiobook`` writes a tape as an audiobook: its sides, one recording or
several in the order given, joined into one, with the stretches where the
player was stopped cut out, and chapters at the pauses between songs, at
each sound of a jingle, or at given times. Both bring the recording
to one loudness, see encode().

    readalongbox_import.py chime side-a.wav 41.2 42.4 chime.wav
    readalongbox_import.py turns side-a.wav chime.wav
    readalongbox_import.py book --title "Peter Pan" --audio side-a.wav \\
        --chime chime.wav --pages scans/peter-pan --tag 04A1B2C3D4E5F6 \\
        --out /media/$USER/READALONG/books/peter-pan
    readalongbox_import.py audiobook --title "Jungle Book" --audio side-a.wav \\
        --audio side-b.wav --cover cover.jpg --tag 04C1D2E3F4A5B6 --pauses \\
        --out /media/$USER/READALONG/books/jungle-book
    readalongbox_import.py tag

Needs ffmpeg and ffprobe on PATH, numpy, and pyscard for ``tag``.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import readalongbox  # noqa: E402

SR = 16000
FRAME = 512
HOP = 256  # 16 ms per feature frame
BANDS = 24
BAND_LO_HZ, BAND_HI_HZ = 300.0, 7000.0
CHIME_BAND_FRACTION = 0.2


def decode(path: Path, sr: int = SR) -> np.ndarray:
    """Decode any format ffmpeg reads to mono float32 at ``sr``."""
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-ac", "1", "-ar", str(sr),
         "-f", "s16le", "-"], check=True, capture_output=True).stdout
    return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0


def features(x: np.ndarray, sr: int = SR) -> np.ndarray:
    """Log band energies, one row of BANDS values per HOP samples. Logs make
    the match insensitive to recording level, and band energies to the
    phase drift that tape wow puts between two plays of the same chime."""
    if len(x) < FRAME:
        return np.zeros((0, BANDS), dtype=np.float32)
    frames = sliding_window_view(x, FRAME)[::HOP] * np.hanning(FRAME).astype(np.float32)
    power = np.abs(np.fft.rfft(frames, axis=1)) ** 2
    freqs = np.fft.rfftfreq(FRAME, 1.0 / sr)
    edges = np.geomspace(BAND_LO_HZ, BAND_HI_HZ, BANDS + 1)
    idx = np.clip(np.searchsorted(freqs, edges), 1, len(freqs))
    bands = np.stack([power[:, a:max(b, a + 1)].sum(axis=1)
                      for a, b in zip(idx[:-1], idx[1:], strict=True)], axis=1)
    return np.log10(bands + 1e-8).astype(np.float32)


def match_scores(signal: np.ndarray, chime: np.ndarray, sr: int = SR) -> np.ndarray:
    """Pearson correlation of the chime's features against every window of
    the signal's features, one score per feature frame of the signal.

    Each band is whitened by the recording's own median and spread, and
    only the CHIME_BAND_FRACTION of bands where the chime stands out most
    above the recording take part. A reference cut from the tape carries
    narration and music too, and in the other bands those would match
    narration elsewhere rather than the chime."""
    f, r = features(signal, sr), features(chime, sr)
    k = len(r)
    if k == 0 or len(f) < k:
        return np.zeros(0, dtype=np.float32)
    med, spread = np.median(f, axis=0), f.std(axis=0) + 1e-6
    f, r = (f - med) / spread, (r - med) / spread
    keep = np.argsort(r.mean(axis=0))[-max(1, round(CHIME_BAND_FRACTION * BANDS)):]
    f, r = np.ascontiguousarray(f[:, keep]), r[:, keep]
    r = (r - r.mean()) / (r.std() + 1e-9)
    n_win = len(f) - k + 1
    dot = np.zeros(n_win, dtype=np.float64)
    for j in range(k):
        dot += f[j:j + n_win] @ r[j]
    n = r.size
    c1 = np.concatenate([[0.0], np.cumsum(f.sum(axis=1, dtype=np.float64))])
    c2 = np.concatenate([[0.0], np.cumsum((f.astype(np.float64) ** 2).sum(axis=1))])
    mean = (c1[k:] - c1[:-k]) / n
    var = np.maximum((c2[k:] - c2[:-k]) / n - mean ** 2, 1e-12)
    return (dot / (n * np.sqrt(var))).astype(np.float32)


def detect_turns(signal: np.ndarray, chime: np.ndarray, sr: int = SR,
                 threshold: float = 0.5, min_gap: float = 3.0) -> list[float]:
    """Onset times in seconds of the chime in ``signal``, strongest match
    first within ``min_gap`` seconds, returned in time order."""
    scores = match_scores(signal, chime, sr)
    gap = int(min_gap * sr / HOP)
    picked: list[int] = []
    for i in np.argsort(scores)[::-1]:
        if scores[i] < threshold:
            break
        if all(abs(int(i) - p) >= gap for p in picked):
            picked.append(int(i))
    return sorted(round(p * HOP / sr, 2) for p in picked)


def natural_key(path: Path):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", path.name)]


def ffmpeg(*args: str):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


# Every book is brought to one loudness, so the child does not have to
# reach for the volume keys between books.
LOUDNESS = "I=-18:TP=-1.5:LRA=11"
# A stopped player reads about -95 dB on the UCA222, the leader tape about
# -80 dB, and a playing tape -40 dB or more. A pre-recorded tape can be as
# quiet as a stopped player between two songs, so only STOPPED_SECS or more
# without sound counts as a stop: the leader tape, turning the tape over,
# the end. Sound adding up to less than CLICK_SECS between two stops is the
# player's buttons, and counts as part of the stop.
STOPPED_DB = -70.0
STOPPED_SECS = 5.0
CLICK_SECS = 2.0
LEVEL_RATE = 8000
LEVEL_SECS = 0.1


def find_stops(sound: np.ndarray, step: float = LEVEL_SECS) -> list[tuple[float, float]]:
    """Where the player was stopped, in seconds, from ``sound``: one bool per
    ``step`` seconds, true where the level is above STOPPED_DB. A stop that
    lasts to the end of the recording ends at infinity."""
    n = len(sound)
    edges = np.flatnonzero(np.diff(np.r_[1, sound.astype(np.int8), 1]))
    quiet = [(a, b) for a, b in zip(edges[::2], edges[1::2], strict=True)
             if b - a >= STOPPED_SECS / step]
    merged: list[list[int]] = []
    for a, b in quiet:
        # Merge with the stop before when only clicks lie between, and with
        # the start of the recording.
        before = merged[-1][1] if merged else 0
        if sound[before:a].sum() < CLICK_SECS / step:
            if merged:
                merged[-1][1] = b
            else:
                merged.append([0, b])
        else:
            merged.append([a, b])
    if merged and sound[merged[-1][1]:].sum() < CLICK_SECS / step:
        merged[-1][1] = n
    return [(float(a * step), float(b * step) if b < n else math.inf) for a, b in merged]


def kept_spans(stops: list[tuple[float, float]], gap: float = 1.0) -> list[tuple[float, float]]:
    """The spans of a recording to keep, given where the player was
    stopped: none of a stop at either end, ``gap`` seconds of one between
    two sides. The last stop may end at infinity, when the recording
    ends while it lasts."""
    spans, pos = [], 0.0
    for start, end in stops:
        if start > pos:
            spans.append((pos, start + (gap if math.isfinite(end) else 0.0)))
        pos = end
    if math.isfinite(pos):
        spans.append((pos, math.inf))
    return spans


# A pause between two songs or chapters: at least PAUSE_SECS PAUSE_BELOW_DB
# below the recording's median level. Its chapter starts PAUSE_LEAD_SECS
# before the sound returns, so the first note is not cut.
PAUSE_SECS = 1.0
PAUSE_BELOW_DB = 30.0
PAUSE_LEAD_SECS = 0.3


def find_pauses(levels: np.ndarray, step: float = LEVEL_SECS) -> list[float]:
    """Where a chapter starts after each pause, in seconds, from ``levels``,
    the level in dB per ``step`` seconds. Quiet at either end is no pause."""
    n = len(levels)
    if not n:
        return []
    quiet = levels < np.median(levels) - PAUSE_BELOW_DB
    edges = np.flatnonzero(np.diff(np.r_[0, quiet.astype(np.int8), 0]))
    starts = []
    for a, b in zip(edges[::2], edges[1::2], strict=True):
        if a > 0 and b < n and b - a >= PAUSE_SECS / step:
            starts.append(round(float(max(a, b - PAUSE_LEAD_SECS / step) * step), 2))
    return starts


def levels(inputs: list[str], graph: str) -> np.ndarray:
    """The level in dB per LEVEL_SECS of the joined recording."""
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", *inputs, "-filter_complex",
         f"{graph},aresample={LEVEL_RATE}[out]", "-map", "[out]", "-f", "s16le", "-"],
        check=True, capture_output=True).stdout
    step = int(LEVEL_RATE * LEVEL_SECS)
    x = np.frombuffer(raw, dtype="<i2")
    frames = x[:len(x) // step * step].reshape(-1, step).astype(np.float32) / 32768.0
    rms = np.sqrt(np.mean(frames * frames, axis=1))
    return 20 * np.log10(np.maximum(rms, 1e-6))


def encode(sources: list[Path], out: Path, cut_stops: bool = False):
    """Join ``sources`` into one mono Ogg Vorbis file at LOUDNESS, with
    rumble below 40 Hz removed. ``cut_stops`` removes where the player was
    stopped, at either end and where the tape was turned over, leaving one
    second of silence between the sides. A time in ``sources`` is then
    not the same time in ``out``.

    loudnorm runs twice: the first pass measures, and the second applies
    one gain to the whole recording, so the quiet and loud passages of a
    tape keep their difference."""
    inputs = [a for path in sources for a in ("-i", str(path))]
    # concat needs its inputs in one format, and tape sides may have been
    # digitized apart.
    n = len(sources)
    graph = "".join(f"[{i}:a]aresample=44100,aformat=channel_layouts=mono[s{i}];"
                    for i in range(n))
    graph += "".join(f"[s{i}]" for i in range(n)) + f"concat=n={n}:v=0:a=1,highpass=f=40"
    spans = kept_spans(find_stops(levels(inputs, graph) > STOPPED_DB)) if cut_stops else []
    if spans:
        # aselect dropped no audio frames in ffmpeg 8.0.1, so each span is
        # cut out with atrim.
        k = len(spans)
        graph += f",asplit={k}" + "".join(f"[c{i}]" for i in range(k)) + ";"
        for i, (a, b) in enumerate(spans):
            end = f":end={b:.3f}" if math.isfinite(b) else ""
            graph += f"[c{i}]atrim=start={a:.3f}{end},asetpts=PTS-STARTPTS[d{i}];"
        graph += "".join(f"[d{i}]" for i in range(k)) + f"concat=n={k}:v=0:a=1"
    measured = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", *inputs, "-filter_complex",
         f"{graph},loudnorm={LOUDNESS}:print_format=json[out]", "-map", "[out]",
         "-f", "null", "-"], check=True, capture_output=True, text=True).stderr
    m = json.loads(re.findall(r"\{[^{}]*\}", measured)[-1])
    if m["input_i"] in ("-inf", "inf"):  # silence: there is nothing to normalize
        norm = ""
    else:
        norm = (f",loudnorm={LOUDNESS}:linear=true:measured_I={m['input_i']}"
                f":measured_TP={m['input_tp']}:measured_LRA={m['input_lra']}"
                f":measured_thresh={m['input_thresh']}:offset={m['target_offset']}")
    # loudnorm resamples to 192 kHz internally and outputs at that rate.
    ffmpeg(*inputs, "-filter_complex", f"{graph}{norm},aresample=44100[out]",
           "-map", "[out]", "-c:a", "libvorbis", "-q:a", "4", str(out))


def toml_value(value) -> str:
    """TOML for the values book.toml holds. JSON string escapes are valid
    TOML basic-string escapes."""
    if isinstance(value, list):
        return "[" + ", ".join(toml_value(v) for v in value) + "]"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    return repr(value)


def write_book_toml(path: Path, book: dict):
    path.write_text("".join(f"{k} = {toml_value(v)}\n" for k, v in book.items()),
                    encoding="utf-8")


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------

def cmd_chime(args) -> int:
    ffmpeg("-i", str(args.recording), "-ss", str(args.start), "-to", str(args.end),
           "-ac", "1", "-ar", str(SR), str(args.out))
    print(f"wrote {args.out} ({args.end - args.start:.2f} s)")
    return 0


def cmd_turns(args) -> int:
    signal, chime = decode(args.recording), decode(args.chime)
    turns = detect_turns(signal, chime, threshold=args.threshold, min_gap=args.min_gap)
    scores = match_scores(signal, chime)
    for t in turns:
        print(f"{t:8.2f}  score {scores[int(t * SR / HOP)]:.2f}")
    print(f"{len(turns)} turns, {len(turns) + 1} pages")
    return 0


def cmd_book(args) -> int:
    if args.turns is None and args.chime is None:
        print("give --chime to detect the turns, or --turns", file=sys.stderr)
        return 2
    pages = []
    if args.pages:
        pages = sorted((p for p in args.pages.iterdir()
                        if p.suffix.lower() in readalongbox.IMAGE_EXTS), key=natural_key)

    with tempfile.TemporaryDirectory() as tmp:
        # The turns are found in the encoded recording, whose times the box
        # plays by, after the leader and the end were cut.
        audio = Path(tmp) / "audio.ogg"
        encode([args.audio], audio, cut_stops=True)
        if args.turns is not None:
            turns = [float(t) for t in args.turns.split(",") if t.strip()]
        else:
            turns = detect_turns(decode(audio), decode(args.chime),
                                 threshold=args.threshold, min_gap=args.min_gap)
        if pages and len(pages) != len(turns) + 1:
            print(f"{len(pages)} page images but {len(turns)} turns found "
                  f"({', '.join(f'{t:.2f}' for t in turns)}). Adjust --threshold "
                  "or give --turns.", file=sys.stderr)
            return 1
        out = args.out
        out.mkdir(parents=True, exist_ok=True)
        # Content only: copying the timestamps failed on WSL's drvfs.
        shutil.copyfile(audio, out / "audio.ogg")

    book: dict = {"title": args.title, "audio": "audio.ogg", "turns": turns}
    scale = ["-vf", "scale=-2:'min(1080,ih)'", "-q:v", "3"]
    if args.cover:
        ffmpeg("-i", str(args.cover), *scale, str(out / "cover.jpg"))
        book["cover"] = "cover.jpg"
    if pages:
        names = [f"page-{i:02d}.jpg" for i in range(len(pages))]
        for src, name in zip(pages, names, strict=True):
            ffmpeg("-i", str(src), *scale, str(out / name))
        book["pages"] = names
    if args.tag:
        book["tags"] = [readalongbox.normalize_tag(t) for t in args.tag]
    write_book_toml(out / readalongbox.BOOK_FILE, book)

    loaded = readalongbox.load_book(out)
    print(f"{out}: {loaded.title!r}, {loaded.page_count} pages, "
          f"turns at {', '.join(f'{t:.2f}' for t in loaded.turns) or 'none'}")
    return 0


def duration(path: Path) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "csv=p=0", str(path)],
                         check=True, capture_output=True, text=True).stdout
    return round(float(out), 1)


def cmd_audiobook(args) -> int:
    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    audio = out / "audio.ogg"
    encode(args.audio, audio, cut_stops=True)
    # The chapters are found in the encoded recording, whose times the box
    # plays by, after the stops were cut.
    if args.chapters is not None:
        chapters = [float(t) for t in args.chapters.split(",") if t.strip()]
    elif args.chime is not None:
        chapters = detect_turns(decode(audio), decode(args.chime),
                                threshold=args.threshold, min_gap=args.min_gap)
    elif args.pauses:
        chapters = find_pauses(levels(["-i", str(audio)], "[0:a]anull"))
    else:
        chapters = []
    book: dict = {"title": args.title, "audio": "audio.ogg", "duration": duration(audio)}
    if chapters:
        book["chapters"] = chapters
    if args.cover:
        ffmpeg("-i", str(args.cover), "-vf", "scale=-2:'min(1080,ih)'", "-q:v", "3",
               str(out / "cover.jpg"))
        book["cover"] = "cover.jpg"
    if args.tag:
        book["tags"] = [readalongbox.normalize_tag(t) for t in args.tag]
    write_book_toml(out / readalongbox.BOOK_FILE, book)

    loaded = readalongbox.load_book(out)
    minutes, seconds = divmod(round(loaded.duration), 60)
    n = len(args.audio)
    print(f"{out}: {loaded.title!r}, audiobook of {minutes}:{seconds:02d} "
          f"from {n} recording{'s' if n > 1 else ''}, {loaded.page_count} chapters")
    if loaded.turns:
        print("chapters start at " + ", ".join(
            "0:00" if t == 0 else f"{int(t // 60)}:{t % 60:04.1f}" for t in (0.0, *loaded.turns)))
    return 0


def cmd_tag(args) -> int:
    try:
        from smartcard.System import readers
    except ImportError:
        print("pyscard is not installed (pip install pyscard)", file=sys.stderr)
        return 1
    reader = readalongbox.tag_reader(readers())
    if reader is None:
        print("no PC/SC reader found; is pcscd running?", file=sys.stderr)
        return 1
    print(f"place a tag on {reader}", file=sys.stderr)
    deadline = time.monotonic() + args.timeout
    while time.monotonic() < deadline:
        conn = reader.createConnection()
        try:
            conn.connect()
            uid = readalongbox.uid_from_response(*conn.transmit(readalongbox.GET_UID_APDU))
            conn.disconnect()
        except Exception:
            uid = None
        if uid:
            print(uid)
            return 0
        time.sleep(0.25)
    print("no tag seen", file=sys.stderr)
    return 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("chime", help="cut the reference chime out of a recording")
    p.add_argument("recording", type=Path)
    p.add_argument("start", type=float, help="seconds")
    p.add_argument("end", type=float, help="seconds")
    p.add_argument("out", type=Path)
    p.set_defaults(func=cmd_chime)

    def detection_args(p):
        p.add_argument("--threshold", type=float, default=0.5,
                       help="minimum correlation for a chime (default 0.5)")
        p.add_argument("--min-gap", type=float, default=3.0,
                       help="minimum seconds between two turns (default 3)")

    p = sub.add_parser("turns", help="print the chimes found in a recording")
    p.add_argument("recording", type=Path)
    p.add_argument("chime", type=Path)
    detection_args(p)
    p.set_defaults(func=cmd_turns)

    p = sub.add_parser("book", help="write a book directory")
    p.add_argument("--title", required=True)
    p.add_argument("--audio", type=Path, required=True, help="the tape side recording")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--chime", type=Path, help="reference chime, from the chime command")
    p.add_argument("--turns", help="comma-separated seconds in the book's audio, "
                   "after the stops are cut, instead of --chime")
    p.add_argument("--pages", type=Path, help="directory of page scans, in name order")
    p.add_argument("--cover", type=Path, help="cover image; else the first page scan")
    p.add_argument("--tag", action="append", help="RFID tag UID; repeat for more tags")
    detection_args(p)
    p.set_defaults(func=cmd_book)

    p = sub.add_parser("audiobook", help="write an audiobook directory")
    p.add_argument("--title", required=True)
    p.add_argument("--audio", type=Path, action="append", required=True,
                   help="a tape side recording; repeat for each side, in order")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--cover", type=Path, help="cover image")
    p.add_argument("--tag", action="append", help="RFID tag UID; repeat for more tags")
    chapters = p.add_mutually_exclusive_group()
    chapters.add_argument("--pauses", action="store_true",
                          help="start a chapter after each pause, as between songs")
    chapters.add_argument("--chime", type=Path,
                          help="start a chapter at each sound of this jingle, from chime")
    chapters.add_argument("--chapters", help="comma-separated seconds where chapters start")
    detection_args(p)
    p.set_defaults(func=cmd_audiobook)

    p = sub.add_parser("tag", help="print the UID of the tag on a PC/SC reader")
    p.add_argument("--timeout", type=float, default=30.0)
    p.set_defaults(func=cmd_tag)

    args = parser.parse_args(argv)
    if args.cmd != "tag" and shutil.which("ffmpeg") is None:
        print("ffmpeg is not on PATH", file=sys.stderr)
        return 1
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
