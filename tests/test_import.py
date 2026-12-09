# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: BSD-3-Clause

"""Chime detection and book writing in readalongbox's
tools/readalongbox_import.py, on the synthetic recordings from
tools/make_demo_book.py."""

import importlib.util
import math
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import numpy as np
import pytest

import readalongbox

TOOLS = Path(__file__).resolve().parent.parent / "apps" / "readalongbox" / "tools"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, TOOLS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


imp = _load("readalongbox_import")
demo = _load("make_demo_book")
SR = imp.SR
FRAME_SECONDS = imp.HOP / SR


def test_detects_every_chime():
    turns = (3.0, 11.5, 20.25, 27.0)
    signal = demo.synth_recording(SR, turns=turns, seconds=32.0, seed=7)
    found = imp.detect_turns(signal, demo.synth_chime(SR))
    assert len(found) == len(turns)
    assert np.allclose(found, turns, atol=2 * FRAME_SECONDS)


def test_detection_ignores_recording_level():
    turns = (4.0, 15.0)
    signal = 0.3 * demo.synth_recording(SR, turns=turns, seconds=20.0, seed=3)
    found = imp.detect_turns(signal, demo.synth_chime(SR))
    assert np.allclose(found, turns, atol=2 * FRAME_SECONDS)


def test_no_chime_no_turns():
    signal = demo.synth_recording(SR, turns=(), seconds=20.0, seed=5)
    assert imp.detect_turns(signal, demo.synth_chime(SR)) == []


def test_reference_cut_from_the_recording():
    """The workflow cuts the reference out of the tape itself, so it
    carries the narration and hiss of that spot."""
    turns = (5.0, 12.0, 19.5)
    signal = demo.synth_recording(SR, turns=turns, seconds=25.0, seed=11)
    chime = signal[int(12.0 * SR):int(12.9 * SR)]
    found = imp.detect_turns(signal, chime)
    assert np.allclose(found, turns, atol=2 * FRAME_SECONDS)


def test_short_signal():
    assert imp.detect_turns(np.zeros(100, np.float32), demo.synth_chime(SR)) == []


def test_toml_value_roundtrip(tmp_path):
    book = {"title": 'Bambi "2" \\ æøå', "turns": [1.5, 20.0], "tags": ["04A1"]}
    imp.write_book_toml(tmp_path / "book.toml", book)
    assert tomllib.loads((tmp_path / "book.toml").read_text(encoding="utf-8")) == book


def test_natural_key():
    names = [Path(n) for n in ("scan-10.png", "scan-2.png", "scan-1.png")]
    assert [p.name for p in sorted(names, key=imp.natural_key)] == [
        "scan-1.png", "scan-2.png", "scan-10.png"]


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_book_end_to_end(tmp_path):
    raw = tmp_path / "raw"
    assert demo.main([str(raw)]) == 0
    chime = raw / "chime.wav"
    assert imp.main(["chime", str(raw / "side-a.wav"), "6.0", "6.9", str(chime)]) == 0
    out = tmp_path / "books" / "demo"
    assert imp.main(["book", "--title", "Demo", "--audio", str(raw / "side-a.wav"),
                     "--chime", str(chime), "--pages", str(raw / "scans"),
                     "--tag", "04:a1:b2:c3", "--out", str(out)]) == 0
    book = readalongbox.load_book(out)
    assert np.allclose(book.turns, demo.DEMO_TURNS, atol=2 * FRAME_SECONDS)
    assert len(book.pages) == len(demo.DEMO_TURNS) + 1
    assert book.tags == ("04A1B2C3",)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_book_cuts_the_stops_and_finds_the_turns_after_the_cut(tmp_path):
    raw = tmp_path / "raw"
    demo.main([str(raw)])
    chime = raw / "chime.wav"
    assert imp.main(["chime", str(raw / "side-a.wav"), "6.0", "6.9", str(chime)]) == 0
    sr = 44100  # the demo's rate, so the chime cut from side-a.wav matches
    stopped = np.zeros(8 * sr, dtype=np.float32)
    # The player stopped on the leader tape before the side and after it.
    demo.write_wav(tmp_path / "tape.wav",
                   np.concatenate([stopped, demo.synth_recording(sr), stopped]), sr)
    out = tmp_path / "book"
    assert imp.main(["book", "--title", "Demo", "--audio", str(tmp_path / "tape.wav"),
                     "--chime", str(chime), "--out", str(out)]) == 0
    book = readalongbox.load_book(out)
    assert np.allclose(book.turns, demo.DEMO_TURNS, atol=2 * FRAME_SECONDS)
    assert imp.duration(out / "audio.ogg") == pytest.approx(demo.DEMO_SECONDS, abs=0.1)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_book_refuses_page_count_mismatch(tmp_path):
    raw = tmp_path / "raw"
    demo.main([str(raw)])
    (raw / "scans" / "scan-5.png").unlink()
    rc = imp.main(["book", "--title", "Demo", "--audio", str(raw / "side-a.wav"),
                   "--turns", "6,13.5,21,28.25", "--pages", str(raw / "scans"),
                   "--out", str(tmp_path / "out")])
    assert rc == 1
    assert not (tmp_path / "out").exists()


def loudness(path: Path) -> float:
    """Integrated loudness in LUFS, as ffmpeg's ebur128 measures it."""
    err = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(path),
                          "-af", "ebur128", "-f", "null", "-"],
                         check=True, capture_output=True, text=True).stderr
    return float(re.findall(r"I:\s+(-?[\d.]+) LUFS", err)[-1])


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_audiobook_joins_the_sides_and_cuts_the_stops(tmp_path):
    sr = 22050
    stopped = lambda seconds: np.zeros(int(seconds * sr), dtype=np.float32)  # noqa: E731
    song = lambda seconds, seed: demo.synth_recording(  # noqa: E731
        sr, turns=(), seconds=seconds, seed=seed)
    # Side A has a pause of 2 s between two songs, as quiet as a stopped player.
    side_a = np.concatenate([song(1.0, 1), stopped(2), song(2.0, 3)])
    side_b = 0.2 * song(2.0, 2)
    # One recording of the whole tape: the player stopped before side A,
    # while the tape was turned over, and after side B.
    demo.write_wav(tmp_path / "tape.wav",
                   np.concatenate([stopped(6), side_a, stopped(8), side_b, stopped(6)]), sr)
    out = tmp_path / "books" / "tape"
    assert imp.main(["audiobook", "--title", "Tape", "--tag", "0C",
                     "--audio", str(tmp_path / "tape.wav"), "--out", str(out)]) == 0
    book = readalongbox.load_book(out)
    assert book.audiobook and book.tags == ("0C",)
    # Side A's 5 s and side B's 2 s, with a second of silence between them.
    assert book.duration == pytest.approx(8.0, abs=0.1)
    assert loudness(book.audio) == pytest.approx(-18.0, abs=1.0)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_audiobook_joins_sides_recorded_apart(tmp_path):
    sides = []
    for name, seconds, sr in (("side-a.wav", 3.0, 22050), ("side-b.wav", 2.0, 48000)):
        demo.write_wav(tmp_path / name,
                       demo.synth_recording(sr, turns=(), seconds=seconds), sr)
        sides += ["--audio", str(tmp_path / name)]
    out = tmp_path / "tape"
    assert imp.main(["audiobook", "--title", "Tape", *sides, "--out", str(out)]) == 0
    assert readalongbox.load_book(out).duration == pytest.approx(5.0, abs=0.2)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_book_keeps_its_length_and_comes_out_at_the_loudness(tmp_path):
    quiet = tmp_path / "quiet.wav"
    sr = 22050
    demo.write_wav(quiet, 0.1 * demo.synth_recording(sr), sr)
    out = tmp_path / "book"
    assert imp.main(["book", "--title", "Demo", "--audio", str(quiet),
                     "--turns", "6,13.5", "--out", str(out)]) == 0
    assert loudness(out / "audio.ogg") == pytest.approx(-18.0, abs=1.0)
    assert imp.duration(out / "audio.ogg") == pytest.approx(demo.DEMO_SECONDS, abs=0.1)


@pytest.mark.parametrize("stops, spans", [
    ([], [(0.0, math.inf)]),
    ([(0.0, 2.0), (5.0, 11.0), (13.0, math.inf)], [(2.0, 6.0), (11.0, 13.0)]),
    ([(5.0, 11.0), (13.0, 17.0)], [(0.0, 6.0), (11.0, 14.0), (17.0, math.inf)]),
    ([(0.0, math.inf)], []),
])
def test_kept_spans(stops, spans):
    assert imp.kept_spans(stops) == spans


def _sound(*runs):
    """Bools per LEVEL_SECS from (seconds, has_sound) runs."""
    step = imp.LEVEL_SECS
    return np.concatenate([np.full(round(sec / step), on) for sec, on in runs])


@pytest.mark.parametrize("runs, stops", [
    # a pause between songs is no stop
    ([(10, True), (3, False), (10, True)], []),
    # waiting, a click, the leader tape, side A, turning over with clicks,
    # side B, the end and the eject click
    ([(120, False), (0.5, True), (12, False), (600, True), (10, False), (0.5, True),
      (20, False), (0.5, True), (20, False), (480, True), (110, False), (0.5, True),
      (5, False)],
     [(0.0, 132.5), (732.5, 783.5), (1263.5, math.inf)]),
    # a recording that starts and ends with sound
    ([(30, True), (8, False), (30, True)], [(30.0, 38.0)]),
])
def test_find_stops(runs, stops):
    found = imp.find_stops(_sound(*runs))
    assert [(round(a, 3), round(b, 3)) for a, b in found] == stops


def _levels(*runs):
    """dB per LEVEL_SECS from (seconds, dB) runs."""
    step = imp.LEVEL_SECS
    return np.concatenate([np.full(round(sec / step), db, dtype=np.float32) for sec, db in runs])


def test_find_pauses():
    lead = imp.PAUSE_LEAD_SECS
    found = imp.find_pauses(_levels((0.5, -90), (30, -20), (3, -95), (40, -22), (0.5, -60),
                                    (20, -20), (2, -100)))
    # The 0.5 s dip within a song is no pause, nor is quiet at either end.
    assert found == pytest.approx([33.5 - lead])


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_audiobook_finds_chapters_at_the_pauses(tmp_path):
    sr = 22050
    song = lambda seconds, seed: demo.synth_recording(  # noqa: E731
        sr, turns=(), seconds=seconds, seed=seed)
    pause = np.zeros(int(2.0 * sr), dtype=np.float32)
    demo.write_wav(tmp_path / "songs.wav",
                   np.concatenate([song(4, 1), pause, song(4, 2), pause, song(3, 3)]), sr)
    out = tmp_path / "songs"
    assert imp.main(["audiobook", "--title", "Songs", "--audio", str(tmp_path / "songs.wav"),
                     "--pauses", "--out", str(out)]) == 0
    book = readalongbox.load_book(out)
    assert book.audiobook and book.page_count == 3
    assert book.turns == pytest.approx([6.0 - imp.PAUSE_LEAD_SECS, 12.0 - imp.PAUSE_LEAD_SECS],
                                       abs=0.15)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_audiobook_finds_chapters_at_a_jingle(tmp_path):
    raw = tmp_path / "raw"
    demo.main([str(raw)])
    chime = raw / "chime.wav"
    assert imp.main(["chime", str(raw / "side-a.wav"), "6.0", "6.9", str(chime)]) == 0
    out = tmp_path / "story"
    assert imp.main(["audiobook", "--title", "Story", "--audio", str(raw / "side-a.wav"),
                     "--chime", str(chime), "--out", str(out)]) == 0
    book = readalongbox.load_book(out)
    assert book.audiobook
    assert np.allclose(book.turns, demo.DEMO_TURNS, atol=2 * FRAME_SECONDS)
