# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: BSD-3-Clause

"""Book loading, page timing and tag handling in readalongbox.py.

The Readalongbox class needs a GPU renderer and is exercised by running the
app; these tests cover the module-level functions it is built on.
"""

import os
import pathlib
import queue
import struct
import time
import tomllib
from pathlib import Path

import pygame
import pytest

import readalongbox
from readalongbox import Book, BookError

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def state_dir(tmp_path, monkeypatch):
    """Keeps the app's bookmarks out of the home directory of whoever
    runs the tests."""
    path = tmp_path / "state"
    monkeypatch.setenv("READALONGBOX_STATE_DIR", str(path))
    return path


def write_book(directory: Path, toml: str, files=("audio.ogg",)) -> Path:
    directory.mkdir(parents=True)
    for name in files:
        (directory / name).write_bytes(b"")
    (directory / "book.toml").write_text(toml, encoding="utf-8")
    return directory


def test_load_minimal_book(tmp_path):
    book = readalongbox.load_book(write_book(tmp_path / "b", 'audio = "audio.ogg"\n'))
    assert book.title == "b"
    assert book.turns == ()
    assert book.page_count == 1
    assert book.cover is None


def test_load_full_book(tmp_path):
    d = write_book(tmp_path / "pp", """
title = "Peter Pan"
audio = "audio.ogg"
turns = [10, 20.5]
pages = ["p0.jpg", "p1.jpg", "p2.png"]
tags = ["04:a1:b2:c3", "DEADBEEF"]
""", files=("audio.ogg", "p0.jpg", "p1.jpg", "p2.png"))
    book = readalongbox.load_book(d)
    assert book.title == "Peter Pan"
    assert book.turns == (10.0, 20.5)
    assert book.cover == d / "p0.jpg"
    assert book.tags == ("04A1B2C3", "DEADBEEF")


@pytest.mark.parametrize("toml, files, message", [
    ('title = "x"\n', ("audio.ogg",), "audio is missing"),
    ('audio = "a.wav"\n', ("a.wav",), "is not one of"),
    ('audio = "gone.ogg"\n', (), "does not exist"),
    ('audio = "audio.ogg"\nturns = [5, 3]\n', ("audio.ogg",), "increasing"),
    ('audio = "audio.ogg"\nturns = [0, 3]\n', ("audio.ogg",), "positive"),
    ('audio = "audio.ogg"\nturns = ["5"]\n', ("audio.ogg",), "list of seconds"),
    ('audio = "audio.ogg"\nturns = [5]\npages = ["p.jpg"]\n',
     ("audio.ogg", "p.jpg"), "1 pages need 0 turns"),
    ('audio = "audio.ogg"\ntags = ["xyz"]\n', ("audio.ogg",), "not a hex UID"),
    ('audio = "audio.ogg"\ntags = ["ABC"]\n', ("audio.ogg",), "not a hex UID"),
    ('audio = \n', ("audio.ogg",), "book.toml"),
    ('audio = "audio.ogg"\nturns = [5, inf]\n', ("audio.ogg",), "finite"),
    ('audio = "audio.ogg"\nturns = [5, nan, 9]\n', ("audio.ogg",), "finite"),
    ('audio = "audio.ogg"\nturns = [5]\npages = [{x = 1}]\n', ("audio.ogg",),
     "pages must be a file name"),
    ('audio = "audio.ogg"\nturns = [5]\nchapters = [5]\n', ("audio.ogg",), "not both"),
    ('audio = "audio.ogg"\nchapters = [5, 3]\n', ("audio.ogg",), "chapters must be positive"),
    ('audio = "audio.ogg"\npages = ["p.jpg"]\n', ("audio.ogg", "p.jpg"), "pages need turns"),
])
def test_load_book_rejects(tmp_path, toml, files, message):
    with pytest.raises(BookError, match=message):
        readalongbox.load_book(write_book(tmp_path / "b", toml, files))


def test_load_book_rejects_text_that_is_not_utf8(tmp_path):
    d = write_book(tmp_path / "b", "")
    (d / "book.toml").write_bytes('title = "Bj\xf8rn"\naudio = "audio.ogg"\n'.encode("latin-1"))
    with pytest.raises(BookError, match="UTF-8"):
        readalongbox.load_book(d)
    assert readalongbox.load_library([tmp_path]) == ([], [
        "b: book.toml is not UTF-8 text"])


def test_library_reports_a_book_on_a_failing_stick(tmp_path, monkeypatch):
    write_book(tmp_path / "a", 'audio = "audio.ogg"\n')
    is_file = Path.is_file

    def failing(self):
        if self.name == "audio.ogg":
            raise OSError(5, "Input/output error")
        return is_file(self)

    monkeypatch.setattr(Path, "is_file", failing)
    books, errors = readalongbox.load_library([tmp_path])
    assert books == [] and errors == ["a: Input/output error"]


def test_library_sorts_and_reports(tmp_path):
    write_book(tmp_path / "b", 'title = "bambi"\naudio = "audio.ogg"\ntags = ["01"]\n')
    write_book(tmp_path / "a", 'title = "Aristocats"\naudio = "audio.ogg"\ntags = ["01"]\n')
    write_book(tmp_path / "broken", 'audio = "missing.ogg"\n', files=())
    (tmp_path / "not-a-book").mkdir()
    books, errors = readalongbox.load_library([tmp_path, tmp_path / "absent"])
    assert [b.title for b in books] == ["Aristocats", "bambi"]
    assert any(e.startswith("broken:") for e in errors)
    assert "b: tag 01 is also on a" in errors
    assert readalongbox.book_for_tag(books, "01").title == "Aristocats"
    assert readalongbox.book_for_tag(books, "02") is None


def test_books_roots(monkeypatch):
    monkeypatch.delenv("READALONGBOX_BOOKS_DIR", raising=False)
    assert readalongbox.books_roots()[0] == Path("/media/readalong/books")
    monkeypatch.setenv("READALONGBOX_BOOKS_DIR", os.pathsep.join(["/x", "/y"]))
    assert readalongbox.books_roots() == [Path("/x"), Path("/y")]


def test_usb_books_dir_matches_fstab_mountpoint():
    config = tomllib.loads((ROOT / "configs/rpi.toml").read_text(encoding="utf-8"))
    fstab = config["kiosk"]["apps"]["readalongbox"]["fstab"]
    assert [line.split()[1] for line in fstab] == [str(readalongbox.USB_BOOKS_DIR.parent)]


@pytest.mark.parametrize("t, page", [
    (0.0, 0), (9.99, 0), (10.0, 1), (15.0, 1), (20.0, 2), (999.0, 2)])
def test_page_at(t, page):
    assert readalongbox.page_at((10.0, 20.0), t) == page


def test_page_start():
    turns = (10.0, 20.0)
    assert [readalongbox.page_start(turns, p) for p in range(4)] == [0.0, 10.0, 20.0, 20.0]
    assert readalongbox.page_start((), 0) == 0.0


def test_fit():
    assert readalongbox.fit(1200, 1600, 1920, 1080) == (810, 1080)
    assert readalongbox.fit(400, 100, 1920, 1080) == (1920, 480)


def test_wrap_words():
    lines = readalongbox.wrap_words("a bb ccc dddddddd e", len, 6)
    assert lines == ["a bb", "ccc", "dddddddd", "e"]
    assert readalongbox.wrap_words("", len, 6) == []


def test_uid_from_response():
    assert readalongbox.uid_from_response([0x04, 0xA1, 0x0B], 0x90, 0x00) == "04A10B"
    assert readalongbox.uid_from_response([0x04], 0x63, 0x00) is None
    assert readalongbox.uid_from_response([], 0x90, 0x00) is None


def test_reader_uids_are_normalized_tags():
    uid = readalongbox.uid_from_response([0x04, 0xA1, 0xB2, 0xC3], 0x90, 0x00)
    assert readalongbox.normalize_tag(uid) == uid


def _book(name):
    return Book(Path(name), name, Path(name) / "audio.ogg", (), None, (), ())


def test_tag_action():
    a, b = _book("a"), _book("b")
    assert readalongbox.tag_action(a, None, False) == "open"
    assert readalongbox.tag_action(b, a, False) == "open"
    assert readalongbox.tag_action(a, a, False) == "play"
    assert readalongbox.tag_action(a, a, True) == "open"
    assert readalongbox.tag_action(None, a, False) == "unknown"


def test_tag_action_after_a_rescan():
    # A rescan replaces every Book object, the playing one included.
    assert readalongbox.tag_action(_book("a"), _book("a"), False) == "play"


def test_tone():
    pcm = readalongbox.tone((440.0, 660.0), 0.1, 8000)
    assert len(pcm) == 2 * 800 * 2 * 2  # two tones, 800 frames, stereo, 16 bit


@pytest.fixture
def headless_app(tmp_path, monkeypatch):
    """The app without a display. The books' audio files are empty, so
    pygame cannot load them and Playback runs the pages on the clock."""
    for name, tag in (("a", "0A"), ("b", "0B")):
        write_book(tmp_path / name, f'title = "{name}"\naudio = "audio.ogg"\n'
                   f'turns = [0.2, 0.4]\ntags = ["{tag}"]\n')
    monkeypatch.setenv("READALONGBOX_BOOKS_DIR", str(tmp_path))
    monkeypatch.setattr(readalongbox, "pcsc_readers", None)
    monkeypatch.setattr(readalongbox, "gpiozero", None)
    monkeypatch.setattr(readalongbox, "DeviceManager", None)
    app = readalongbox.Readalongbox(headless=True)
    yield app
    app.playback.stop()
    pygame.quit()


def test_headless_tags_open_play_and_switch(headless_app):
    app = headless_app
    assert app.renderer is None
    assert [b.title for b in app.books] == ["a", "b"]
    app.handle_tag("0A")
    assert app.state == "reading" and app.book.title == "a"
    assert not app.playback.paused  # a scanned book plays at once
    app.handle_tag("0B")
    assert app.book.title == "b" and not app.playback.paused
    app.handle_tag("FF")
    assert app.book.title == "b"


def test_a_waiting_book_draws_the_play_invite(tmp_path, monkeypatch):
    pytest.importorskip("PIL")
    import gc
    write_book(tmp_path / "a", 'title = "a"\naudio = "audio.ogg"\nturns = [5]\ntags = ["0A"]\n')
    pygame.quit()  # the session may have initialised the dummy driver
    monkeypatch.setenv("SDL_VIDEODRIVER", "offscreen")
    monkeypatch.setenv("SDL_RENDER_DRIVER", "software")
    monkeypatch.setenv("SDL_AUDIODRIVER", "dummy")
    monkeypatch.setenv("READALONGBOX_WINDOWED", "1")
    monkeypatch.setenv("READALONGBOX_BOOKS_DIR", str(tmp_path))
    monkeypatch.setattr(readalongbox, "pcsc_readers", None)
    monkeypatch.setattr(readalongbox, "gpiozero", None)
    monkeypatch.setattr(readalongbox, "DeviceManager", None)
    app = readalongbox.Readalongbox()
    try:
        app.handle_tag("0A")
        app.handle_button("play")  # pause
        app.draw()
        assert app._invite_tex is not None
    finally:
        app.playback.stop()
        # Textures must go before pygame.quit(), or freeing them later crashes.
        app.__dict__.clear()
        gc.collect()
        pygame.quit()


def test_load_audiobook(tmp_path):
    book = readalongbox.load_book(write_book(
        tmp_path / "tape", 'audio = "audio.ogg"\nduration = 2700.5\n'))
    assert book.audiobook and book.duration == 2700.5
    assert not readalongbox.load_book(write_book(
        tmp_path / "ra", 'audio = "audio.ogg"\nturns = [4]\n')).audiobook


def test_load_audiobook_with_chapters(tmp_path):
    book = readalongbox.load_book(write_book(
        tmp_path / "tape", 'audio = "audio.ogg"\nchapters = [30.5, 70]\nduration = 100\n'))
    assert book.audiobook and book.turns == (30.5, 70.0) and book.page_count == 3


@pytest.mark.parametrize("value", ["0", "-3", '"long"', "true", "nan"])
def test_load_book_rejects_a_bad_duration(tmp_path, value):
    with pytest.raises(BookError, match="duration"):
        readalongbox.load_book(write_book(
            tmp_path / "b", f'audio = "audio.ogg"\nduration = {value}\n'))


def test_bookmarks_survive_a_restart(state_dir):
    book = _book("tape")
    marks = readalongbox.Bookmarks(state_dir)
    assert marks.get(book) == 0.0
    marks.set(book, 612.34)
    assert readalongbox.Bookmarks(state_dir).get(book) == 612.3
    marks.clear(book)
    assert readalongbox.Bookmarks(state_dir).get(book) == 0.0
    assert not list(state_dir.glob("*.tmp"))


def test_bookmarks_start_empty_from_a_broken_file(state_dir, capsys):
    state_dir.mkdir()
    (state_dir / "bookmarks.json").write_text("{not json", encoding="utf-8")
    assert readalongbox.Bookmarks(state_dir).positions == {}
    assert "starting without" in capsys.readouterr().out


@pytest.fixture
def audiobook_app(tmp_path, monkeypatch):
    """The headless app with two audiobooks, "tape" (0C) and "other" (0D),
    and a read-along book "a" (0A). The audio files are empty, so the
    positions follow the clock."""
    write_book(tmp_path / "a", 'title = "a"\naudio = "audio.ogg"\nturns = [5]\ntags = ["0A"]\n')
    for name, tag in (("tape", "0C"), ("other", "0D")):
        write_book(tmp_path / name, f'title = "{name}"\naudio = "audio.ogg"\n'
                   f'duration = 600\ntags = ["{tag}"]\n')
    monkeypatch.setenv("READALONGBOX_BOOKS_DIR", str(tmp_path))
    monkeypatch.setattr(readalongbox, "pcsc_readers", None)
    monkeypatch.setattr(readalongbox, "gpiozero", None)
    monkeypatch.setattr(readalongbox, "DeviceManager", None)
    app = readalongbox.Readalongbox(headless=True)
    yield app
    app.playback.stop()
    pygame.quit()


def test_an_audiobook_opens_where_it_was_left(audiobook_app, state_dir):
    app = audiobook_app
    tape = book_for(app, "tape")
    app.bookmarks.set(tape, 100.0)
    app.handle_tag("0C")
    app.handle_button("play")  # pause, so the position stands still
    assert app.playback.position() == pytest.approx(100.0 - readalongbox.RESUME_REWIND_SECS)


def test_an_audiobook_is_bookmarked_when_another_book_is_scanned(audiobook_app, state_dir):
    app = audiobook_app
    app.handle_tag("0C")
    app.playback._offset += 42.0  # as if it had played for 42 seconds
    app.handle_tag("0A")
    saved = readalongbox.Bookmarks(state_dir)
    assert saved.get(book_for(app, "tape")) == pytest.approx(42.0, abs=0.5)
    assert saved.get(book_for(app, "a")) == 0.0  # a read-along book starts over


def test_an_audiobook_is_bookmarked_on_pause_and_while_playing(
        audiobook_app, state_dir, monkeypatch):
    app = audiobook_app
    tape = book_for(app, "tape")
    app.handle_tag("0C")
    app.tick_reading()
    assert app.bookmarks.get(tape) == pytest.approx(0.0, abs=0.5)
    app.playback._offset += 10.0
    app.tick_reading()
    assert app.bookmarks.get(tape) == pytest.approx(0.0, abs=0.5)  # not due yet
    monkeypatch.setattr(app, "_bookmarked_at", time.monotonic() - readalongbox.BOOKMARK_SECS)
    app.tick_reading()
    assert app.bookmarks.get(tape) == pytest.approx(10.0, abs=0.5)
    app.playback._offset += 5.0
    app.handle_button("play")  # pause
    app.tick_reading()
    assert readalongbox.Bookmarks(state_dir).get(tape) == pytest.approx(15.0, abs=0.5)


def test_an_audiobook_played_to_the_end_starts_over(audiobook_app, state_dir):
    app = audiobook_app
    tape = book_for(app, "tape")
    app.bookmarks.set(tape, 300.0)
    app.handle_tag("0C")
    app.handle_tag("0C")
    app.playback._offset = app.playback.end_after
    app.tick_reading()
    assert app.finished_at is not None
    assert readalongbox.Bookmarks(state_dir).get(tape) == 0.0


def test_next_and_prev_move_between_chapters(tmp_path, monkeypatch, state_dir):
    write_book(tmp_path / "songs", 'title = "songs"\naudio = "audio.ogg"\n'
               'chapters = [30, 70]\nduration = 100\ntags = ["0E"]\n')
    monkeypatch.setenv("READALONGBOX_BOOKS_DIR", str(tmp_path))
    monkeypatch.setattr(readalongbox, "pcsc_readers", None)
    monkeypatch.setattr(readalongbox, "gpiozero", None)
    monkeypatch.setattr(readalongbox, "DeviceManager", None)
    app = readalongbox.Readalongbox(headless=True)
    try:
        app.handle_tag("0E")
        app.handle_button("play")  # pause, so the position stands still
        app.handle_button("next")
        assert app.page == 1 and app.playback.paused
        assert app.playback.position() == pytest.approx(30.0)
        # A jump is kept at once, in case the plug is pulled next.
        assert readalongbox.Bookmarks(state_dir).get(app.book) == pytest.approx(30.0)
        app.handle_button("next")
        app.handle_button("next")  # there is no fourth chapter
        assert app.page == 2
        app.handle_button("prev")
        assert app.page == 1
        app.playback._offset += 10.0  # ten seconds into the chapter
        app.handle_button("prev")
        assert app.page == 1 and app.playback.position() == pytest.approx(30.0)
        app.handle_button("prev")
        assert app.page == 0
    finally:
        app.playback.stop()
        pygame.quit()


def test_left_and_right_skip_in_an_audiobook(audiobook_app):
    app = audiobook_app
    app.bookmarks.set(book_for(app, "tape"), 105.0)
    app.handle_tag("0C")
    app.handle_button("play")  # pause, so the position stands still
    app._reading_key(pygame.K_RIGHT)
    assert app.playback.paused
    assert app.playback.position() == pytest.approx(100.0 + readalongbox.SKIP_SECS)
    app._reading_key(pygame.K_LEFT)
    app._reading_key(pygame.K_LEFT)
    assert app.playback.position() == pytest.approx(100.0 - readalongbox.SKIP_SECS)


def book_for(app, title):
    return next(b for b in app.books if b.title == title)


def test_an_audiobook_draws_its_cover_and_progress(tmp_path, monkeypatch):
    import gc
    write_book(tmp_path / "tape", 'title = "tape"\naudio = "audio.ogg"\n'
               'duration = 600\ntags = ["0C"]\n')
    pygame.quit()
    monkeypatch.setenv("SDL_VIDEODRIVER", "offscreen")
    monkeypatch.setenv("SDL_RENDER_DRIVER", "software")
    monkeypatch.setenv("SDL_AUDIODRIVER", "dummy")
    monkeypatch.setenv("READALONGBOX_WINDOWED", "1")
    monkeypatch.setenv("READALONGBOX_BOOKS_DIR", str(tmp_path))
    monkeypatch.setattr(readalongbox, "pcsc_readers", None)
    monkeypatch.setattr(readalongbox, "gpiozero", None)
    monkeypatch.setattr(readalongbox, "DeviceManager", None)
    app = readalongbox.Readalongbox()
    try:
        app.bookmarks.set(app.books[0], 305.0)
        app.handle_tag("0C")
        app.handle_tag("0C")
        app.draw()
        w, h = app.size
        bw = int(w * 0.5)
        x, y = (w - bw) // 2, int(h * 0.9) + 1
        pixels = app.renderer.to_surface()
        assert pixels.get_at((x + 2, y))[:3] == readalongbox.ACCENT  # played half
        assert pixels.get_at((x + bw - 2, y))[:3] == readalongbox.DIM
    finally:
        app.playback.stop()
        app.__dict__.clear()
        gc.collect()
        pygame.quit()


def test_play_on_the_shelf_opens_the_book_playing(headless_app):
    app = headless_app
    app._shelf_key(pygame.K_SPACE)
    assert app.state == "reading" and not app.playback.paused


def test_the_open_books_tag_plays_and_never_pauses(headless_app):
    # A tag the reader loses for a poll and finds again is placed again.
    app = headless_app
    app.handle_tag("0A")
    assert app.book.title == "a" and not app.playback.paused
    app.handle_tag("0A")
    assert not app.playback.paused
    app.handle_button("play")  # pause
    app.handle_tag("0A")
    assert not app.playback.paused


def test_headless_tag_plays_after_an_unknown_tag(headless_app):
    app = headless_app
    app.handle_tag("0A")
    app.handle_tag("FF")  # unknown: rescans the library
    app.handle_tag("0A")
    assert app.book.title == "a" and not app.playback.paused


def test_louder_and_quieter_stop_at_the_ends(headless_app, capsys):
    app = headless_app
    top = len(readalongbox.VOLUME_DB) - 1
    for _ in range(top + 2):
        app.handle_button("louder")
    assert app.volume_level == top
    assert app.playback.gain == 1.0
    for _ in range(top + 2):
        app.handle_button("quieter")
    assert app.volume_level == 0
    assert app.playback.gain == pytest.approx(readalongbox.volume_gain(0))
    # One line per step that changed the volume, none at either end.
    assert capsys.readouterr().out.count("[volume]") == (top - readalongbox.VOLUME_DEFAULT) + top


def test_volume_gains_rise_to_full():
    # A quiet room needs the quietest steps; the app starts at -18 dB,
    # with room both ways.
    assert readalongbox.VOLUME_DB[0] <= -40.0
    assert readalongbox.VOLUME_DB[readalongbox.VOLUME_DEFAULT] == -18.0
    gains = [readalongbox.volume_gain(i) for i in range(len(readalongbox.VOLUME_DB))]
    assert gains == sorted(gains) and gains[-1] == 1.0 and gains[0] < 0.1
    assert len(readalongbox.VOLUME_PITCHES) == len(readalongbox.VOLUME_DB)


def test_rescan_prints_each_error_once(headless_app, tmp_path, capsys):
    write_book(tmp_path / "broken", 'audio = "missing.ogg"\n', files=())
    capsys.readouterr()
    headless_app.rescan()
    headless_app.rescan()
    assert capsys.readouterr().out.count("[books] broken:") == 1
    write_book(tmp_path / "worse", "audio = 1\n", files=())
    headless_app.rescan()
    out = capsys.readouterr().out
    assert out.count("[books] broken:") == 0 and out.count("[books] worse:") == 1


def test_touch_on_the_right_edge(headless_app):
    app = headless_app
    app.size = (1920, 1080)
    app.handle_event(pygame.event.Event(pygame.FINGERDOWN, x=1.0, y=0.5))
    assert app.shelf_idx == 1
    app.handle_event(pygame.event.Event(pygame.MOUSEBUTTONDOWN, pos=(2500, 500), button=1))
    assert app.shelf_idx == 0


def _open_files():
    return {os.readlink(f"/proc/self/fd/{fd}") for fd in os.listdir("/proc/self/fd")
            if os.path.exists(f"/proc/self/fd/{fd}")}


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc")
def test_stop_closes_the_recording(tmp_path):
    import wave
    audio = tmp_path / "audio.wav"
    with wave.open(str(audio), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(bytes(2 * 44100))
    pygame.mixer.init()
    try:
        playback = readalongbox.Playback(True)
        playback.start(Book(tmp_path, "t", audio, (), None, (), ()))
        assert playback.end_after is None and str(audio) in _open_files()
        # An open file keeps the stick's mount busy when the stick is pulled.
        playback.stop()
        assert str(audio) not in _open_files()
    finally:
        pygame.mixer.quit()


class _Named:
    def __init__(self, name):
        self.name = name

    def __str__(self):
        return self.name


class _Reader:
    def createConnection(self):  # noqa: N802, pyscard's name
        raise RuntimeError("reader went away")


@pytest.mark.parametrize("names, picked", [
    # The ACR1552 lists its SAM slot first.
    (["ACS ACR1552 1S CL Reader [ACR1552 1S CL Reader SAM] (RR620-043537) 00 00",
      "ACS ACR1552 1S CL Reader [ACR1552 1S CL Reader PICC] (RR620-043537) 01 00"], 1),
    (["ACS ACR122U PICC Interface 00 00"], 0),
    (["Some Reader 00 00"], 0),
    (["Some Reader [SAM] 00 00"], None),
    ([], None),
])
def test_tag_reader_polls_the_contactless_slot(names, picked):
    found = [_Named(n) for n in names]
    reader = readalongbox.tag_reader(found)
    assert reader is (None if picked is None else found[picked])


def test_tag_reader_survives_a_reader_that_fails(monkeypatch):
    monkeypatch.setattr(readalongbox, "pcsc_readers", lambda: [_Reader()])
    assert readalongbox.TagReader()._poll() is None


def test_headless_pages_follow_the_clock(headless_app):
    app = headless_app
    app.handle_tag("0A")
    app.tick_reading()
    assert app.page == 0
    time.sleep(0.3)
    app.tick_reading()
    assert app.page == 1
    time.sleep(0.2)
    app.tick_reading()
    assert app.page == 2


JACK = "bcm2835 Headphones, bcm2835 Headphones"
HDMI = "vc4-hdmi-0, MAI PCM i2s-hifi-0"


@pytest.mark.parametrize("names, expected", [([HDMI, JACK], JACK), ([HDMI], None)])
def test_pick_audio_device(monkeypatch, names, expected):
    monkeypatch.delenv("READALONGBOX_AUDIO_DEVICE", raising=False)
    monkeypatch.setattr(readalongbox, "get_audio_device_names", lambda _capture: names)
    assert readalongbox.pick_audio_device() == expected


def test_pick_audio_device_honours_override(monkeypatch):
    monkeypatch.setenv("READALONGBOX_AUDIO_DEVICE", HDMI)
    monkeypatch.setattr(readalongbox, "get_audio_device_names", lambda _capture: [JACK])
    assert readalongbox.pick_audio_device() == HDMI


def test_sigterm_stops_the_app(tmp_path):
    import signal
    import subprocess
    import sys
    env = dict(os.environ, READALONGBOX_HEADLESS="1", READALONGBOX_BOOKS_DIR=str(tmp_path),
               SDL_AUDIODRIVER="dummy")
    app = ROOT / "apps/readalongbox/readalongbox.py"
    proc = subprocess.Popen([sys.executable, str(app)], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        deadline = time.monotonic() + 10
        for line in proc.stdout:
            if "headless" in line or time.monotonic() > deadline:
                break
        time.sleep(0.5)
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=5) == -signal.SIGTERM
    finally:
        proc.kill()


# Pins taken by I2C (2, 3), SPI0 (7-11), UART (14, 15) and I2S (18-21).
RESERVED_PINS = {2, 3, 7, 8, 9, 10, 11, 14, 15, 18, 19, 20, 21}


def test_button_pins():
    pins = [pin for pair in readalongbox.BUTTONS.values() for pin in pair]
    assert len(pins) == len(set(pins))
    assert not set(pins) & RESERVED_PINS
    assert readalongbox.BUTTON_KEYS.keys() == readalongbox.BUTTONS.keys()


def test_led_states():
    assert set(readalongbox.led_states(False, False, False).values()) == {"off"}
    assert set(readalongbox.led_states(True, False, True).values()) == {"off"}
    assert set(readalongbox.led_states(True, False, False).values()) == {"on"}
    paused = readalongbox.led_states(True, True, False)
    assert paused.pop("play") == "blink" and set(paused.values()) == {"on"}


@pytest.fixture
def mock_pins():
    gpiozero = pytest.importorskip("gpiozero")
    from gpiozero.pins.mock import MockFactory
    gpiozero.Device.pin_factory = MockFactory()
    yield gpiozero
    gpiozero.Device.pin_factory.reset()
    gpiozero.Device.pin_factory = None


def press(gpiozero, name):
    pin = gpiozero.Device.pin_factory.pin(readalongbox.BUTTONS[name][0])
    pin.drive_low()
    time.sleep(0.1)
    pin.drive_high()
    time.sleep(0.1)


def lit(gpiozero, name):
    return gpiozero.Device.pin_factory.pin(readalongbox.BUTTONS[name][1]).state


def test_button_panel(mock_pins):
    presses = queue.Queue()
    panel = readalongbox.ButtonPanel(presses)
    assert panel.status == "ok"
    press(mock_pins, "next")
    assert presses.get_nowait() == "next"
    panel.show({"play": "on", "prev": "off", "next": "off", "stop": "off"})
    assert lit(mock_pins, "play") and not lit(mock_pins, "stop")
    panel.show(dict.fromkeys(readalongbox.BUTTONS, "blink"))
    seen = set()
    end = time.monotonic() + 1.5
    while time.monotonic() < end and len(seen) < 2:
        seen.add(lit(mock_pins, "stop"))
        time.sleep(0.05)
    assert seen == {True, False}
    panel.close()


def test_button_panel_without_gpio(monkeypatch, mock_pins):
    monkeypatch.setitem(readalongbox.BUTTONS, "prev", (17, 6))  # collides with play
    panel = readalongbox.ButtonPanel(queue.Queue())
    assert panel.status.startswith("unavailable")
    panel.show(dict.fromkeys(readalongbox.BUTTONS, "on"))  # no LEDs, no error


def test_headless_buttons(mock_pins, tmp_path, monkeypatch):
    write_book(tmp_path / "a", 'title = "a"\naudio = "audio.ogg"\nturns = [5, 10]\n'
               'tags = ["0A"]\n')
    monkeypatch.setenv("READALONGBOX_BOOKS_DIR", str(tmp_path))
    monkeypatch.setattr(readalongbox, "pcsc_readers", None)
    monkeypatch.setattr(readalongbox, "DeviceManager", None)
    app = readalongbox.Readalongbox(headless=True)
    try:
        assert app.controls_status() == "ButtonPanel: ok; streamdeck not installed"
        press(mock_pins, "play")
        app.handle_buttons()
        assert app.state == "shelf"  # headless, play on the shelf does nothing
        assert not lit(mock_pins, "play")
        app.handle_tag("0A")
        app.handle_buttons()
        assert not app.playback.paused  # a scanned book plays at once
        assert lit(mock_pins, "next") and lit(mock_pins, "stop")
        press(mock_pins, "play")
        app.handle_buttons()
        assert app.playback.paused
        press(mock_pins, "next")
        app.handle_buttons()
        assert app.page == 1 and app.playback.paused  # turning a page does not start it
        press(mock_pins, "play")
        app.handle_buttons()
        assert not app.playback.paused
        press(mock_pins, "stop")
        app.handle_buttons()
        assert app.state == "shelf" and not lit(mock_pins, "stop")
    finally:
        app.playback.stop()
        for panel in app.panels:
            panel.close()
        pygame.quit()


PLAYING = readalongbox.led_states(True, False, False)


def test_deck_icon():
    assert readalongbox.deck_icon("play", "on", True)[0] == "pause"
    play_color = readalongbox.ICON_COLORS["play"]
    assert readalongbox.deck_icon("play", "blink", True) == ("play", play_color)
    assert readalongbox.deck_icon("play", "blink", False) == ("play", readalongbox.ICON_OFF)
    assert readalongbox.deck_icon("stop", "off", True) == ("stop", readalongbox.ICON_OFF)


@pytest.mark.parametrize("icon", ["play", "pause", "prev", "next", "stop"])
def test_draw_icon(icon):
    pytest.importorskip("PIL")
    img = readalongbox.draw_icon(icon, (255, 0, 0), 80)
    assert img.size == (80, 80)
    assert img.getbbox() is not None  # something was drawn


@pytest.fixture
def deck_panel(tmp_path):
    """A StreamDeckPanel on the library's dummy transport, which reports one
    of every model and accepts every write. Key images are recorded."""
    if readalongbox.DeviceManager is None:
        pytest.skip("needs streamdeck and Pillow")
    presses = queue.Queue()
    panel = readalongbox.StreamDeckPanel(presses, transport="dummy")
    writes = []
    panel.deck.set_key_image = lambda key, image: writes.append(key)
    panel.presses_seen = presses
    panel.writes = writes
    yield panel
    panel.close()


def _book_with_cover(tmp_path):
    cover = tmp_path / "cover.png"
    surf = pygame.Surface((120, 160))
    surf.fill((200, 50, 50))
    pygame.image.save(surf, str(cover))
    return Book(tmp_path, "c", tmp_path / "audio.ogg", (5.0, 9.0), cover, (), ())


ALL_KEYS = list(range(readalongbox.DECK_KEY_COUNT))
KEY = {name: key for key, name in readalongbox.DECK_KEYS.items()}


def test_deck_panel_draws_only_changes(deck_panel, tmp_path):
    assert deck_panel.status == "Stream Deck Mini"
    book = _book_with_cover(tmp_path)
    deck_panel.show(PLAYING, book, 0)
    assert sorted(deck_panel.writes) == ALL_KEYS
    deck_panel.writes.clear()
    deck_panel.show(PLAYING, book, 0)
    assert deck_panel.writes == []
    deck_panel.show(PLAYING, book, 1)
    assert deck_panel.writes == [KEY["page"]]
    assert deck_panel._shown[KEY["page"]] == ("page", 2, 3)
    deck_panel.writes.clear()
    deck_panel.show(PLAYING, book, 2)
    # Next is grayed out on the last page.
    assert sorted(deck_panel.writes) == sorted([KEY["next"], KEY["page"]])
    assert deck_panel._shown[KEY["next"]][5] is False
    deck_panel.writes.clear()
    deck_panel.show(readalongbox.led_states(False, False, False), None, 0)
    assert sorted(deck_panel.writes) == ALL_KEYS  # all black without a book


def _pressed(deck_panel):
    """The button names queued by pressing and releasing every key."""
    for key in ALL_KEYS:
        deck_panel._on_key(deck_panel.deck, key, True)
        deck_panel._on_key(deck_panel.deck, key, False)
    seen = []
    while not deck_panel.presses_seen.empty():
        seen.append(deck_panel.presses_seen.get_nowait())
    return seen


def test_deck_panel_queues_what_each_key_does(deck_panel, tmp_path):
    book = _book_with_cover(tmp_path)
    deck_panel.show(readalongbox.led_states(True, True, False), book, 0)
    # The top of the cover is quieter and louder, the bottom previous and
    # next; the page number is not pressed.
    assert _pressed(deck_panel) == ["play", "quieter", "louder", "prev", "next"]
    deck_panel.show(PLAYING, book, 2)
    assert _pressed(deck_panel) == ["play", "quieter", "louder", "prev"]  # no next on the last


def test_deck_panel_has_no_prev_and_next_in_a_book_of_one_chapter(deck_panel, tmp_path):
    import dataclasses
    book = dataclasses.replace(_book_with_cover(tmp_path), turns=(), audiobook=True)
    deck_panel.show(PLAYING, book, 0)
    # The bottom of the cover plays and pauses, unmarked, and there is no
    # page number.
    assert _pressed(deck_panel) == ["play", "quieter", "louder", "play", "play"]
    assert deck_panel._shown[KEY["prev"]][4] is deck_panel._shown[KEY["next"]][4] is None
    assert deck_panel._shown[KEY["page"]] == ("blank",)


def test_deck_panel_grays_out_volume_at_its_ends(deck_panel, tmp_path):
    book = _book_with_cover(tmp_path)
    top = len(readalongbox.VOLUME_DB) - 1
    deck_panel.show(PLAYING, book, 0, top)
    assert _pressed(deck_panel) == ["play", "quieter", "prev", "next"]
    assert deck_panel._shown[KEY["louder"]][4:6] == ("louder", False)
    assert deck_panel._shown[KEY["quieter"]][4:6] == ("quieter", True)
    deck_panel.writes.clear()
    deck_panel.show(PLAYING, book, 0, 0)
    assert sorted(deck_panel.writes) == sorted([KEY["quieter"], KEY["louder"]])
    assert _pressed(deck_panel) == ["play", "louder", "prev", "next"]


def test_deck_panel_is_black_and_ignores_keys_without_a_book(deck_panel):
    deck_panel.show(readalongbox.led_states(False, False, False), None, 0)
    assert _pressed(deck_panel) == []
    assert set(deck_panel._shown.values()) == {("blank",)}


def test_deck_panel_draws_a_held_key_pressed_in(deck_panel, tmp_path):
    book = _book_with_cover(tmp_path)
    deck_panel.show(PLAYING, book, 0)
    for name in ("louder", "play", "prev"):
        deck_panel.writes.clear()
        deck_panel._on_key(deck_panel.deck, KEY[name], True)
        deck_panel.show(PLAYING, book, 0)
        deck_panel._on_key(deck_panel.deck, KEY[name], False)
        deck_panel.show(PLAYING, book, 0)
        assert deck_panel.writes == [KEY[name], KEY[name]]


def test_deck_panel_pulses_the_play_key_while_a_book_waits(deck_panel, monkeypatch, tmp_path):
    book = _book_with_cover(tmp_path)
    waiting = readalongbox.led_states(True, True, False)
    now = [100.0]
    monkeypatch.setattr(readalongbox.time, "monotonic", lambda: now[0])
    deck_panel.show(waiting, book, 0)
    assert deck_panel._shown[KEY["play"]][1] == "play"
    deck_panel.writes.clear()
    deck_panel.show(waiting, book, 0)
    assert deck_panel.writes == []  # the same step of the pulse
    step = readalongbox.DECK_PULSE_SECS / readalongbox.DECK_PULSE_STEPS
    glows = set()
    for _ in range(readalongbox.DECK_PULSE_STEPS):
        now[0] += step
        deck_panel.show(waiting, book, 0)
        glows.add(deck_panel._shown[KEY["play"]][2])
    assert set(deck_panel.writes) == {KEY["play"]}
    assert len(deck_panel.writes) >= readalongbox.DECK_PULSE_STEPS - 1
    assert min(glows) < 0.01 and max(glows) > 0.99
    deck_panel.show(PLAYING, book, 0)
    assert deck_panel._shown[KEY["play"]] == ("play", "pause", 1.0, False)  # still
    deck_panel.show(readalongbox.led_states(True, False, True), book, 0)
    assert deck_panel._shown[KEY["play"]] == ("blank",)  # finished


def test_deck_cover_tiles_line_up_across_the_gap(tmp_path):
    from PIL import Image
    # A cover in four colours, one per quarter.
    path = tmp_path / "cover.png"
    cover = Image.new("RGB", (100, 100))
    for (x, y), c in {(0, 0): (255, 0, 0), (50, 0): (0, 255, 0),
                      (0, 50): (0, 0, 255), (50, 50): (255, 255, 0)}.items():
        cover.paste(c, (x, y, x + 50, y + 50))
    cover.save(path)
    for (col, row), c in {(0, 0): (255, 0, 0), (1, 0): (0, 255, 0),
                          (0, 1): (0, 0, 255), (1, 1): (255, 255, 0)}.items():
        tile = readalongbox.deck_cover_tile(path, 80, col, row)
        assert tile.size == (80, 80)
        assert tile.getpixel((40, 40)) == c


def test_deck_cover_tile_marks_its_outer_corner(tmp_path):
    from PIL import ImageChops
    path = _book_with_cover(tmp_path).cover
    for col, row, mark in ((0, 1, "prev"), (1, 1, "next"), (0, 0, "quieter"), (1, 0, "louder")):
        plain = readalongbox.deck_cover_tile(path, 80, col, row)
        marked = readalongbox.deck_cover_tile(path, 80, col, row, mark)
        left, top, right, bottom = ImageChops.difference(plain, marked).getbbox()
        # The shadow falls a few pixels below the ring.
        assert top >= 35 if row == 1 else bottom <= 48
        assert right <= 45 if col == 0 else left >= 35
    lit = readalongbox.deck_cover_tile(path, 80, 1, 1, "next")
    off = readalongbox.deck_cover_tile(path, 80, 1, 1, "next", False)
    assert _differ(lit, off)


def test_deck_play_image_glows_from_dull_to_bright():
    dull = readalongbox.deck_play_image("play", 80, 0.0)
    bright = readalongbox.deck_play_image("play", 80, 1.0)
    held = readalongbox.deck_play_image("play", 80, 1.0, True)
    pause = readalongbox.deck_play_image("pause", 80)

    def saturation(img):
        return sum(img.convert("HSV").getchannel("S").tobytes())

    assert saturation(bright) > 2 * saturation(dull)
    assert _differ(bright, held) and _differ(bright, pause)


def test_deck_pulse_rises_and_falls():
    step = readalongbox.DECK_PULSE_SECS / readalongbox.DECK_PULSE_STEPS
    glows = [readalongbox.deck_pulse((i + 0.5) * step)
             for i in range(readalongbox.DECK_PULSE_STEPS)]
    assert glows[0] == 0.0 and max(glows) == 1.0
    assert all(0.0 <= g <= 1.0 for g in glows)


def _differ(a, b):
    from PIL import ImageChops
    return ImageChops.difference(a, b).getbbox() is not None


def test_deck_faces_show_the_state():
    pytest.importorskip("PIL")
    color = readalongbox.ICON_COLORS["play"]
    lit = readalongbox.deck_key_image("play", color, 80)
    off = readalongbox.deck_key_image("play", readalongbox.ICON_OFF, 80)
    held = readalongbox.deck_key_image("play", color, 80, held=True)
    assert lit.size == (80, 80)
    assert _differ(lit, off) and _differ(lit, held)
    # The unavailable key is darker than the lit one.
    assert sum(off.convert("L").tobytes()) < sum(lit.convert("L").tobytes()) / 2


def test_deck_panel_reconnects(deck_panel, monkeypatch):
    monkeypatch.setattr(deck_panel.deck, "connected", lambda: False)
    deck_panel.show(PLAYING, None, 0)
    assert deck_panel.deck is None and deck_panel.status == "no deck"
    deck_panel.show(PLAYING, None, 0)  # within RETRY_SECONDS: no attempt
    assert deck_panel.deck is None
    deck_panel._tried_at -= readalongbox.StreamDeckPanel.RETRY_SECONDS
    deck_panel.show(PLAYING, None, 0)
    assert deck_panel.status == "Stream Deck Mini"


def _bomb_png(path):
    """A PNG whose header claims 60000 x 60000 pixels. Pillow raises
    DecompressionBombError for it, which is not an OSError."""
    import struct
    import zlib

    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data)))

    path.write_bytes(b"\x89PNG\r\n\x1a\n"
                     + chunk(b"IHDR", struct.pack(">IIBBBBB", 60000, 60000, 8, 2, 0, 0, 0))
                     + chunk(b"IDAT", zlib.compress(bytes(100))) + chunk(b"IEND", b""))
    return path


def test_deck_panel_keeps_the_deck_when_a_cover_does_not_decode(deck_panel, tmp_path):
    book = Book(tmp_path, "c", tmp_path / "audio.ogg", (), _bomb_png(tmp_path / "c.png"), (), ())
    deck_panel.show(PLAYING, book, 0)
    assert deck_panel.deck is not None
    assert sorted(deck_panel.writes) == ALL_KEYS


class _Deck:
    closed = False

    def is_visual(self):
        return True

    def key_count(self):
        return 6

    def deck_type(self):
        return "Stream Deck Mini"

    def open(self):
        pass

    def reset(self):
        raise RuntimeError("write failed")

    def close(self):
        self.closed = True


def test_deck_panel_closes_a_deck_it_cannot_set_up(monkeypatch):
    deck = _Deck()
    manager = type("Manager", (), {"enumerate": lambda self: [deck]})
    monkeypatch.setattr(readalongbox, "DeviceManager", lambda transport: manager())
    panel = readalongbox.StreamDeckPanel(queue.Queue())
    assert panel.deck is None and panel.status.startswith("cannot open")
    assert deck.closed


def test_deck_layout_fits_the_mini():
    keys = readalongbox.DECK_KEYS
    assert sorted(keys) == ALL_KEYS
    # Play and the page number on the left; the cover on the four keys on
    # the right, its top two quieter and louder, its bottom two previous
    # and next.
    assert (keys[0], keys[3]) == ("play", "page")
    assert sorted(readalongbox.DECK_COVER_KEYS) == [1, 2, 4, 5]
    assert [keys[k] for k in (1, 2, 4, 5)] == ["quieter", "louder", "prev", "next"]


def test_papirus_hat_present(tmp_path):
    assert not readalongbox.papirus_hat_present(tmp_path)
    (tmp_path / "product").write_bytes(b"PaPiRus ePaper HAT v1.91\0")
    assert readalongbox.papirus_hat_present(tmp_path)
    (tmp_path / "product").write_bytes(b"Inky Impression\0")
    assert not readalongbox.papirus_hat_present(tmp_path)


def test_papirus_buttons_are_the_arcade_controls():
    pins = [pin for pin, _x in readalongbox.PAPIRUS_BUTTONS.values()]
    assert len(pins) == len(set(pins)) == len(readalongbox.BUTTONS)
    assert readalongbox.PAPIRUS_BUTTONS.keys() == readalongbox.BUTTONS.keys()
    xs = sorted(readalongbox.PAPIRUS_BUTTONS, key=lambda n: readalongbox.PAPIRUS_BUTTONS[n][1])
    assert xs == ["stop", "prev", "play", "next"]
    # Pressing the leftmost button must do what the leftmost label says.
    assert [readalongbox.PAPIRUS_BUTTONS[n][0] for n in xs] == [21, 20, 26, 16]


def test_framebuffer_bytes_inverts_and_pads():
    Image = pytest.importorskip("PIL.Image")
    white = Image.new("1", (3, 2), 1)
    data = readalongbox.framebuffer_bytes(white, 16)
    assert len(data) == 16 * 2
    assert data[:12] == bytes(12)  # white is written as XRGB black
    black = readalongbox.framebuffer_bytes(Image.new("1", (3, 2), 0), 12)
    assert black[:3] == b"\xff\xff\xff"


def _icon_cell(frame, name):
    x = readalongbox.PAPIRUS_BUTTONS[name][1]
    half = readalongbox.PAPIRUS_ICON // 2
    cell = frame.crop((x - half, 2, x + half, 2 + 2 * half)).convert("L")
    return sum(cell.tobytes()) / (4 * half * half)  # mean, 0 black to 255 white


def test_papirus_frame(tmp_path):
    pytest.importorskip("PIL")
    size = (264, 176)
    shelf = readalongbox.papirus_frame(readalongbox.led_states(False, False, False),
                                       None, 0, None, size)
    assert shelf.size == size and shelf.mode == "1"
    pressed = readalongbox.papirus_frame(PLAYING, _book_with_cover(tmp_path), 1, "next", size)
    assert _icon_cell(pressed, "next") < 128 < _icon_cell(pressed, "prev")


def test_papirus_frame_has_no_page_number_for_a_book_of_one_chapter(tmp_path):
    pytest.importorskip("PIL")
    import dataclasses
    from PIL import ImageChops
    audiobook = dataclasses.replace(_book_with_cover(tmp_path), turns=(), audiobook=True)
    readalong = dataclasses.replace(audiobook, turns=(5.0,), audiobook=False)
    blank = dataclasses.replace(audiobook, title="")
    size = (264, 176)
    frames = [readalongbox.papirus_frame(PLAYING, b, 0, None, size)
              for b in (audiobook, readalong, blank)]
    # The page number shows, in the right half, only for the read-along book.
    right = (size[0] // 2, 60, size[0], size[1])
    assert ImageChops.difference(frames[0], frames[1]).crop(right).getbbox()
    assert not ImageChops.difference(frames[0], frames[2]).crop((size[0] // 2, 90, *size)).getbbox()


def test_papirus_frame_with_a_cover_that_does_not_decode(tmp_path):
    pytest.importorskip("PIL")
    book = Book(tmp_path, "c", tmp_path / "audio.ogg", (), _bomb_png(tmp_path / "c.png"), (), ())
    assert readalongbox.papirus_frame(PLAYING, book, 0, None, (264, 176)).size == (264, 176)


@pytest.fixture
def papirus(tmp_path, monkeypatch, mock_pins):
    """A PapirusPanel on mock pins, with a fake sysfs and a regular file as
    the framebuffer device."""
    pytest.importorskip("PIL")
    graphics, dev = tmp_path / "graphics", tmp_path / "dev"
    dev.mkdir()
    fb = graphics / "fb0"
    fb.mkdir(parents=True)
    (fb / "name").write_text("repaperdrmfb\n")
    (fb / "stride").write_text("1056\n")
    (fb / "virtual_size").write_text("264,176\n")
    (dev / "fb0").write_bytes(b"")
    presses = queue.Queue()
    flushes = []
    monkeypatch.setattr(readalongbox, "framebuffer_flush",
                        lambda f: flushes.append(pathlib.Path(f.name).stat().st_size))
    panel = readalongbox.PapirusPanel(presses, graphics, dev)
    panel.flushes = flushes
    for pin, _x in readalongbox.PAPIRUS_BUTTONS.values():
        mock_pins.Device.pin_factory.pin(pin).drive_high()  # the HAT's pull-ups
    panel.presses_seen = presses
    panel.fb_file = dev / "fb0"
    yield panel
    panel.close()


def click(gpiozero, name):
    pin = gpiozero.Device.pin_factory.pin(readalongbox.PAPIRUS_BUTTONS[name][0])
    pin.drive_low()
    time.sleep(0.1)
    pin.drive_high()
    time.sleep(0.1)


def test_papirus_panel_draws_changes_and_presses(papirus, mock_pins):
    assert papirus.status == "264x176, ok"
    papirus.show(PLAYING, None, 0)
    assert papirus.fb_file.stat().st_size == 1056 * 176
    papirus.fb_file.write_bytes(b"")
    papirus.show(PLAYING, None, 0)
    assert papirus.fb_file.stat().st_size == 0  # unchanged, not redrawn
    click(mock_pins, "prev")
    assert papirus.presses_seen.get_nowait() == "prev"
    assert papirus.presses_seen.empty()
    papirus.show(PLAYING, None, 0)
    assert papirus.fb_file.stat().st_size == 1056 * 176  # a press redraws


def test_papirus_panel_finds_a_late_display(papirus, tmp_path):
    (tmp_path / "graphics" / "fb0" / "name").write_text("vc4drmfb\n")
    panel = readalongbox.PapirusPanel(queue.Queue(), tmp_path / "graphics", tmp_path / "dev")
    try:
        assert panel.status.startswith("no display")
        (tmp_path / "graphics" / "fb0" / "name").write_text("repaperdrmfb\n")
        panel.show(PLAYING, None, 0)  # within RETRY_SECONDS: no attempt
        assert panel.fb is None
        panel._tried_at -= readalongbox.PapirusPanel.RETRY_SECONDS
        panel.show(PLAYING, None, 0)
        assert panel.fb == tmp_path / "dev" / "fb0"
    finally:
        panel.close()


def test_papirus_hat_replaces_the_arcade_buttons(mock_pins, tmp_path, monkeypatch):
    pytest.importorskip("PIL")
    hat = tmp_path / "hat"
    hat.mkdir()
    (hat / "product").write_bytes(b"PaPiRus ePaper HAT v1.91\0")
    monkeypatch.setattr(readalongbox, "HAT_DIR", hat)
    monkeypatch.setattr(readalongbox, "GRAPHICS_DIR", tmp_path / "graphics")
    monkeypatch.setenv("READALONGBOX_BOOKS_DIR", str(tmp_path / "books"))
    monkeypatch.setattr(readalongbox, "pcsc_readers", None)
    monkeypatch.setattr(readalongbox, "DeviceManager", None)
    app = readalongbox.Readalongbox(headless=True)
    try:
        assert [type(p).__name__ for p in app.panels] == ["PapirusPanel"]
        assert "ButtonPanel: off" in app.controls_status()
    finally:
        app.playback.stop()
        for panel in app.panels:
            panel.close()
        pygame.quit()


def test_papirus_panel_flushes_each_frame_it_writes(papirus):
    # The repaper driver draws on a mode set, not on write().
    papirus.show(PLAYING, None, 0)
    assert papirus.flushes == [1056 * 176]


def test_framebuffer_flush_forces_a_mode_set(monkeypatch, tmp_path):
    calls = []

    def ioctl(f, request, arg):
        if request == readalongbox.FBIOGET_VSCREENINFO:
            struct.pack_into("I", arg, 0, 264)
            struct.pack_into("I", arg, readalongbox.FB_VAR_ACTIVATE, 0x4)
        calls.append((request, bytes(arg)))

    monkeypatch.setattr(readalongbox.fcntl, "ioctl", ioctl)
    with open(tmp_path / "fb", "wb") as f:
        readalongbox.framebuffer_flush(f)
    assert [request for request, _arg in calls] == [readalongbox.FBIOGET_VSCREENINFO,
                                                     readalongbox.FBIOPUT_VSCREENINFO]
    put = calls[1][1]
    assert struct.unpack_from("I", put, 0)[0] == 264
    activate = struct.unpack_from("I", put, readalongbox.FB_VAR_ACTIVATE)[0]
    assert activate == 0x4 | readalongbox.FB_ACTIVATE_FORCE
