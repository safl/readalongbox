# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: BSD-3-Clause

"""The game modes, played through Smashbox on SDL's offscreen video driver
and its software renderer, which need neither a display nor GL."""

import gc
import os
import signal
import threading
import time

import pygame
import pytest

import smashbox


def test_count_press():
    assert smashbox.count_press("12", "", "1") == "1"
    assert smashbox.count_press("12", "1", "2") == "12"
    assert smashbox.count_press("12", "", "2") is None
    assert smashbox.count_press("12", "1", "3") is None
    assert smashbox.count_press("7", "", "7") == "7"
    # A repeated first digit starts the number over instead of failing it.
    assert smashbox.count_press("10", "1", "1") == "1"
    assert smashbox.count_press("11", "1", "1") == "11"
    assert smashbox.count_press("21", "2", "3") is None


@pytest.mark.parametrize("end, rows", [(9, 1), (30, 3)])
def test_count_row_layout(end, rows):
    w, h = 1920, 1080
    cells = smashbox.count_row_layout(end, w, h)
    assert [n for n, _x, _y in cells] == list(range(1, end + 1))
    ys = sorted({y for _n, _x, y in cells})
    assert len(ys) == rows
    # Below the big target in the middle of the screen, above the edge.
    assert h * 0.7 < ys[0] and ys[-1] < h * 0.95
    assert all(w * 0.1 < x < w * 0.9 for _n, x, _y in cells)
    assert cells[-1][2] == ys[-1]  # the last number is on the bottom row


def test_every_game_has_a_colour_and_title():
    games = set(smashbox.Smashbox.GAME_STATES)
    assert set(smashbox.SEQUENCES) < games
    assert set(smashbox.SEQUENCE_RESET) == set(smashbox.SEQUENCES)
    assert set(smashbox.Smashbox.MODE_COLORS) == games
    assert set(smashbox.PAPIRUS_TITLES) == games


@pytest.fixture
def app(monkeypatch):
    pygame.quit()  # the session may have initialised the dummy driver
    monkeypatch.setenv("SDL_VIDEODRIVER", "offscreen")
    # Smashbox asks for an accelerated renderer; the hint bypasses that.
    monkeypatch.setenv("SDL_RENDER_DRIVER", "software")
    monkeypatch.setenv("SDL_AUDIODRIVER", "dummy")
    monkeypatch.setenv("SMASHBOX_WINDOWED", "1")
    monkeypatch.setattr(smashbox, "papirus_hat_present", lambda: False)
    app = smashbox.Smashbox()
    yield app
    # pytest holds the app until after teardown; its Textures must go
    # before pygame.quit(), or freeing them later crashes.
    app.__dict__.clear()
    gc.collect()
    pygame.quit()


def type_keys(app, keys):
    for ch in keys:
        app._target_next_at = 0.0  # skip the pause after a hit
        app.handle_event(pygame.event.Event(
            pygame.KEYDOWN, key=ord(ch), unicode=ch, mod=0, scancode=0))


def play(app, game):
    while app.game_state != game:
        app.toggle_game_mode()


def test_counting_to_30(app):
    play(app, "counting-30")
    assert app.target[1] == "1"
    type_keys(app, "2")  # wrong key
    assert app._count_pos == 1
    type_keys(app, "".join(str(n) for n in range(1, 12)))
    assert app._count_pos == 12
    type_keys(app, "1")
    assert app._number_typed == "1" and app.target[1] == "12"
    app.draw()  # the half-typed number renders
    type_keys(app, "3")  # wrong second digit starts the number over
    assert app._number_typed == "" and app._count_pos == 12
    type_keys(app, "112")  # a double-tapped first digit still counts
    assert app._count_pos == 13
    type_keys(app, "".join(str(n) for n in range(13, 31)))
    assert app._count_pos == 31 and app.target[1] == "0"
    app.draw()
    assert app._banner_text == "COUNTING  ·  30/30"
    type_keys(app, "0")
    assert app._count_pos == 1 and app.target[1] == "1"


def test_counting_to_9_is_unchanged(app):
    play(app, "counting")
    type_keys(app, "123456789")
    assert app._count_pos == 10 and app.target[1] == "0"
    app.draw()
    assert app._banner_text == "COUNTING  ·  9/9"
    type_keys(app, "0")
    assert app._count_pos == 1



def test_alphabet(app):
    play(app, "alphabet")
    assert app.target == ("letter", "A", None)
    type_keys(app, "b")  # wrong key
    assert app._count_pos == 1
    type_keys(app, "abc")  # a lower-case press counts
    assert app._count_pos == 4 and app.target[1] == "D"
    type_keys(app, "DEFGHIJKLMNOPQRSTUVWXY")
    assert app._count_pos == 26 and app.target[1] == "Z"
    app.draw()  # the 26-letter strip renders
    type_keys(app, "Z")
    assert app._count_pos == 27 and app.target[1] == "A"
    assert app._count_fanfare_bursts  # the row-complete fanfare
    app.draw()
    assert app._banner_text == "ALPHABET  ·  26/26"
    # After Z, A starts the row over and counts as its first letter.
    type_keys(app, "A")
    assert app._count_pos == 2 and app.target[1] == "B"


def test_game_cycle(app):
    seen = [app.game_state]
    for _ in smashbox.Smashbox.GAME_STATES:
        app.toggle_game_mode()
        seen.append(app.game_state)
    assert seen == [*smashbox.Smashbox.GAME_STATES, "smash"]


def test_input_waits_out_the_celebrations(app):
    play(app, "counting-30")
    type_keys(app, "1")
    type_keys(app, "".join(str(n) for n in range(2, 30)))
    assert app._count_pos == 30
    app.handle_event(pygame.event.Event(
        pygame.KEYDOWN, key=pygame.K_3, unicode="3", mod=0, scancode=0))
    # Still inside the 0.40 s after hitting 29: the press is not taken.
    assert app._number_typed == "" and app._count_pos == 30
    type_keys(app, "30")
    assert app._count_pos == 31 and app.target[1] == "0"
    # Hitting 30 queues the fanfare and holds input for its length.
    assert app._count_fanfare_bursts and app._count_fanfare_sounds
    wait = app._target_next_at - time.monotonic()
    assert app.COUNT_FANFARE_SECS - 1 < wait <= app.COUNT_FANFARE_SECS
    app.handle_event(pygame.event.Event(
        pygame.KEYDOWN, key=pygame.K_0, unicode="0", mod=0, scancode=0))
    assert app._count_pos == 31


def test_zero_is_a_wrong_key_during_the_count(app):
    play(app, "counting-30")
    type_keys(app, "0")
    assert app._count_pos == 1
    type_keys(app, "123456789")
    type_keys(app, "0")  # 10 starts with 1
    assert app._count_pos == 10 and app._number_typed == ""


def test_switching_game_drops_a_half_typed_number(app):
    play(app, "counting-30")
    type_keys(app, "1234567891")
    assert app._number_typed == "1"
    app.toggle_game_mode()
    assert app.game_state == "whack-a-mole" and app._number_typed == ""
    play(app, "counting-30")
    assert app._count_pos == 1 and app.target[1] == "1"


def test_papirus_presses_reach_the_app(app, monkeypatch):
    class Panel:
        shown = None

        def show(self, *state):
            self.shown = state

    volumes = []
    monkeypatch.setattr(smashbox, "set_jack_volume", volumes.append)
    app.papirus = Panel()
    theme = app.theme_idx
    for name in ("game", "theme", "vol+", "vol-", "vol-", "vol+"):
        app.papirus_presses.put(name)
    app.handle_papirus()
    assert app.game_state == "counting" and app.theme_idx != theme
    # vol+ at the cap sets nothing.
    top, step = smashbox.VOLUME_MAX_DB, smashbox.VOLUME_STEP_DB
    assert volumes == [top - step, top - 2 * step, top - step]
    assert app.papirus.shown == (
        "counting", smashbox.THEME_ORDER[app.theme_idx], top - step)



def chord(app, key, mod):
    app.handle_event(pygame.event.Event(
        pygame.KEYDOWN, key=key, unicode="", mod=mod, scancode=0))


def test_ctrl_shortcuts_cycle_game_and_theme(app):
    chord(app, pygame.K_g, pygame.KMOD_LCTRL)
    assert app.game_state == "counting"
    theme = app.theme_idx
    chord(app, pygame.K_t, pygame.KMOD_RCTRL)
    assert app.theme_idx == theme + 1
    # The chord is not a wrong key in a game, and a plain g is.
    assert app._target_shake_until == 0.0
    chord(app, pygame.K_g, 0)
    assert app.game_state == "counting" and app._target_shake_until > 0.0
    # Ctrl held down while g is pressed again and again.
    for _ in smashbox.Smashbox.GAME_STATES:
        chord(app, pygame.K_g, pygame.KMOD_LCTRL)
    assert app.game_state == "counting"
    for _ in smashbox.THEME_ORDER:
        chord(app, pygame.K_t, pygame.KMOD_LCTRL)
    assert app.theme_idx == theme + 1



def test_number_shortcuts_pick_game_and_theme(app):
    for n, game in enumerate(smashbox.Smashbox.GAME_STATES, 1):
        chord(app, getattr(pygame, f"K_{n}"), pygame.KMOD_LCTRL)
        assert app.game_state == game
    for n, theme in enumerate(smashbox.THEME_ORDER, 1):
        chord(app, getattr(pygame, f"K_{n}"), pygame.KMOD_RSHIFT)
        assert smashbox.THEME_ORDER[app.theme_idx] == theme
    # Picking the running game starts it over.
    chord(app, pygame.K_2, pygame.KMOD_LCTRL)
    type_keys(app, "12")
    assert app._count_pos == 3
    chord(app, pygame.K_2, pygame.KMOD_LCTRL)
    assert app.game_state == "counting" and app._count_pos == 1
    # A number past the last game or theme is no shortcut.
    chord(app, pygame.K_9, pygame.KMOD_LCTRL)
    chord(app, pygame.K_9, pygame.KMOD_LSHIFT)
    assert app.game_state == "counting"
    assert smashbox.THEME_ORDER[app.theme_idx] == smashbox.THEME_ORDER[-1]


def use_theme(app, name):
    while smashbox.THEME_ORDER[app.theme_idx] != name:
        app.cycle_theme()


@pytest.mark.parametrize("theme", sorted(smashbox.THEME_CAST))
def test_a_theme_cast_plays_whack_a_mole(app, theme):
    use_theme(app, theme)
    play(app, "whack-a-mole")
    mascot, _sample = app._mascot()
    assert app._mascot() in smashbox.THEME_CAST[theme]["mascots"]
    app.draw()  # the home and the popping mascot render
    hit = app.target[1]
    type_keys(app, hit)
    assert app.game_hits == 1
    # The hit sends the mascot's clip flying.
    clip_tex = app.clip_textures[mascot][0]
    assert any(s.tex is clip_tex for s in app.sprites)
    app.draw()


@pytest.mark.parametrize("theme", sorted(smashbox.THEME_CAST))
def test_a_faded_sprite_does_not_hide_the_cast(app, theme):
    # A flying sprite fades out by lowering the alpha of the clip's
    # texture, which the home, the mascot and the strip draw too.
    use_theme(app, theme)
    play(app, "whack-a-mole")
    cast = smashbox.THEME_CAST[theme]
    clips = [c for c, _sample in cast["mascots"]]
    textures = [app.clip_textures[c][0] for c in (*clips, cast["home"])]
    for tex in textures:
        tex.alpha = 0
    app.draw()
    assert app.clip_textures[app._mascot()[0]][0].alpha == 255
    assert app.clip_textures[cast["home"]][0].alpha == 255
    play(app, "alphabet")
    type_keys(app, "A")
    for tex in textures:
        tex.alpha = 0
    app.draw()
    assert app.clip_textures[clips[0]][0].alpha == 255


def test_a_hit_plays_the_call_of_the_character_it_brings(app):
    played = []
    app._play = played.append  # the fixture's teardown clears it
    use_theme(app, "farm")
    play(app, "counting")
    mascots = smashbox.THEME_CAST["farm"]["mascots"]
    for n in range(1, 4):
        played.clear()
        type_keys(app, str(n))
        assert played[0] is app.snd_cast[mascots[n - 1][1]]


@pytest.mark.parametrize("theme", sorted(smashbox.THEME_CAST))
def test_a_theme_cast_fills_the_strip(app, theme):
    use_theme(app, theme)
    play(app, "alphabet")
    type_keys(app, "ABC")
    app.draw()
    play(app, "counting")
    type_keys(app, "123456789")  # through the fanfare
    app._count_fanfare_bursts[:] = [(0.0, 10, 10)] * 4
    app.draw()



def line_text(spans):
    return "".join(v for kind, v, _fg, _bg in spans if kind == "text")


def test_shell_runs_a_line():
    sh = smashbox.Shell(cols=60)
    for ch in "hgx!":
        sh.type(ch, 0.0)
    sh.backspace()
    assert sh.input == "hgx" and sh.last == "!"
    sh.enter(0.0)
    texts = [line_text(spans) for spans in sh.lines]
    assert texts[0].endswith(" hgx")      # the prompt and the line
    assert texts[1] == "hgx"              # printed back in rainbow colours
    clips = [v for kind, v, _fg, _bg in sh.lines[2] if kind == "clip"]
    assert clips == [smashbox.CLIP_DOG, smashbox.CLIP_PIG, smashbox.CLIP_XYLOPHONE]
    assert "hund" in texts[2] and "xylofon" in texts[2]
    assert texts[3].startswith("installing hgx [")
    sh.tick(smashbox.Shell.JOB_SECS)
    assert line_text(sh.lines[3]) == " OK  hgx installed" and not sh.jobs


@pytest.mark.parametrize("cols", [30, 45, 60])
def test_shell_lines_fit_the_terminal(cols):
    sh = smashbox.Shell(cols=cols)
    for _ in range(3):
        for ch in "hgsukbflmtvx":
            sh.type(ch, 0.0)
        sh.enter(0.0)
    sh.run("ls", 0.0)
    sh.run("help", 0.0)
    for now in (0.5, smashbox.Shell.JOB_SECS):  # running, then finished bars
        sh.tick(now)
        for spans in sh.lines:
            assert sum(smashbox.span_cells(sp) for sp in spans) <= cols


def test_shell_help_counts_the_games():
    assert smashbox.SHELL_GAMES == len(smashbox.Smashbox.GAME_STATES)


def test_every_theme_draws_its_ambient(app):
    for _ in smashbox.THEME_ORDER:
        app.cycle_theme()
        app.spawn_ambient(0.1)
        for _ in range(20):
            app.burst(100, 100, "A")
        app.draw()  # a shape missing from the cache raises KeyError


def test_shell_commands():
    sh = smashbox.Shell(cols=60)
    sh.run("whoami", 0.0)
    assert line_text(sh.lines[-1]) == "smashbox"
    sh.run("help", 0.0)
    assert any("Ctrl+G" in line_text(spans) for spans in sh.lines)
    sh.run("clear", 0.0)
    assert sh.lines == []
    for _ in range(sh.MAX_LINES + 5):
        sh.enter(0.0)
    assert len(sh.lines) == sh.MAX_LINES


def test_the_shell_game(app):
    play(app, "shell")
    assert app.target is None
    for ch in "hej":
        app.handle_event(pygame.event.Event(
            pygame.KEYDOWN, key=ord(ch), unicode=ch, mod=0, scancode=0))
    assert app.shell.input == "hej" and app._target_shake_until == 0.0
    app.draw()
    app.handle_event(pygame.event.Event(
        pygame.KEYDOWN, key=pygame.K_RETURN, unicode="\r", mod=0, scancode=0))
    assert app.shell.input == "" and app.shell.jobs
    # A click is not a wrong answer in the shell.
    app.handle_event(pygame.event.Event(
        pygame.MOUSEBUTTONDOWN, pos=(500, 500), button=1))
    assert app._target_shake_until == 0.0
    app.draw()
    chord(app, pygame.K_g, pygame.KMOD_LCTRL)
    assert app.game_state == "smash"


def test_sigterm_ends_the_main_loop(app):
    # SDL turns SIGTERM into a QUIT event, which run() ignores.
    previous = signal.getsignal(signal.SIGTERM)
    stopped_by_watchdog = []

    def watchdog():
        stopped_by_watchdog.append(True)
        app.running = False

    term = threading.Timer(0.3, os.kill, (os.getpid(), signal.SIGTERM))
    guard = threading.Timer(5.0, watchdog)
    term.start()
    guard.start()
    try:
        app.run()
    finally:
        guard.cancel()
        signal.signal(signal.SIGTERM, previous)
    assert not stopped_by_watchdog
