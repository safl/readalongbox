# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: BSD-3-Clause

"""Chime detection and book writing in readalongbox's
tools/readalongbox_import.py, on the synthetic recordings from
tools/make_demo_book.py."""

import importlib.util
import shutil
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
def test_book_refuses_page_count_mismatch(tmp_path):
    raw = tmp_path / "raw"
    demo.main([str(raw)])
    (raw / "scans" / "scan-5.png").unlink()
    rc = imp.main(["book", "--title", "Demo", "--audio", str(raw / "side-a.wav"),
                   "--turns", "6,13.5,21,28.25", "--pages", str(raw / "scans"),
                   "--out", str(tmp_path / "out")])
    assert rc == 1
    assert not (tmp_path / "out").exists()


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_audiobook_joins_the_sides(tmp_path):
    sides = []
    for name, seconds in (("side-a.wav", 3.0), ("side-b.wav", 2.0)):
        demo.write_wav(tmp_path / name,
                       demo.synth_recording(22050, turns=(), seconds=seconds), 22050)
        sides.append(tmp_path / name)
    out = tmp_path / "books" / "tape"
    args = ["audiobook", "--title", "Tape", "--tag", "0C"]
    for side in sides:
        args += ["--audio", str(side)]
    assert imp.main([*args, "--out", str(out)]) == 0
    book = readalongbox.load_book(out)
    assert book.audiobook
    assert book.duration == pytest.approx(5.0, abs=0.1)
    assert book.tags == ("0C",)
