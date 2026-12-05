# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: BSD-3-Clause

"""Host-side helpers in scripts/rpi_image_customize.py.

The script imports cijoe at module level; only the helpers are tested
here, so a stub stands in for it.
"""

import importlib.util
import os
import pty
import select
import struct
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "rpi_image_customize.py"


@pytest.fixture(scope="module")
def script():
    misc = types.ModuleType("cijoe.core.misc")
    misc.download = None
    stubs = {
        "cijoe": types.ModuleType("cijoe"),
        "cijoe.core": types.ModuleType("cijoe.core"),
        "cijoe.core.misc": misc,
    }
    saved = {name: sys.modules.get(name) for name in stubs}
    sys.modules.update(stubs)
    try:
        spec = importlib.util.spec_from_file_location("rpi_image_customize", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        yield module
    finally:
        for name, mod in saved.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod


def _elf(path, program_header_types):
    """Write a minimal 64-bit little-endian ELF with the given program
    header types and return its path."""
    phoff, phentsize = 64, 56
    header = bytearray(64)
    header[:6] = b"\x7fELF\x02\x01"
    struct.pack_into("<Q", header, 0x20, phoff)
    struct.pack_into("<HH", header, 0x36, phentsize, len(program_header_types))
    body = b"".join(struct.pack("<I", t) + bytes(phentsize - 4)
                    for t in program_header_types)
    path.write_bytes(bytes(header) + body)
    path.chmod(0o755)
    return path


PT_LOAD, PT_INTERP = 1, 3


def test_static_elf_detection(script, tmp_path):
    assert script._is_static_elf(_elf(tmp_path / "static", [PT_LOAD]))
    assert not script._is_static_elf(_elf(tmp_path / "dynamic", [PT_LOAD, PT_INTERP]))
    (tmp_path / "text").write_text("#!/bin/sh\n")
    assert not script._is_static_elf(tmp_path / "text")


def _which(mapping):
    return lambda name: mapping.get(name)


def test_prefers_qemu_aarch64_static(script, monkeypatch, tmp_path):
    monkeypatch.setattr(script.shutil, "which", _which({
        "qemu-aarch64-static": "/usr/bin/qemu-aarch64-static",
        "qemu-aarch64": str(_elf(tmp_path / "qemu-aarch64", [PT_LOAD])),
    }))
    assert script._find_qemu_aarch64() == "/usr/bin/qemu-aarch64-static"


def test_accepts_static_qemu_aarch64(script, monkeypatch, tmp_path):
    static = str(_elf(tmp_path / "qemu-aarch64", [PT_LOAD]))
    monkeypatch.setattr(script.shutil, "which", _which({"qemu-aarch64": static}))
    assert script._find_qemu_aarch64() == static


def test_rejects_dynamic_qemu_aarch64(script, monkeypatch, tmp_path):
    dynamic = str(_elf(tmp_path / "qemu-aarch64", [PT_LOAD, PT_INTERP]))
    monkeypatch.setattr(script.shutil, "which", _which({"qemu-aarch64": dynamic}))
    assert script._find_qemu_aarch64() is None


def test_image_is_trixie():
    config = (SCRIPT.parent.parent / "configs/rpi.toml").read_text(encoding="utf-8")
    assert config.count("-raspios-trixie-arm64-lite.img.xz") == 2


def test_install_script_disables_cloud_init(script):
    install = script._render_install_script()
    assert "touch /etc/cloud/cloud-init.disabled" in install
    assert "systemctl mask userconfig.service" in install


def test_cloud_init_seeds_are_removed(script, monkeypatch, tmp_path):
    monkeypatch.setattr(script, "_run_sudo", subprocess.call)
    for name in (*script.CLOUD_INIT_SEEDS, "config.txt", "cmdline.txt"):
        (tmp_path / name).write_text("x\n")
    assert script._remove_cloud_init_seeds(tmp_path) == 0
    assert sorted(p.name for p in tmp_path.iterdir()) == ["cmdline.txt", "config.txt"]


def test_pi_user_gets_a_login_shell(script):
    # Pi OS already has pi, with /usr/sbin/nologin, so setting the shell
    # inside the useradd branch would not reach it.
    install = script._render_install_script()
    created = install.index("useradd --create-home --shell /bin/bash pi")
    branch_end = install.index("fi\n", created)
    assert install.index("usermod --shell /bin/bash pi\n") > branch_end
    assert "rm -f /etc/ssh/sshd_config.d/rename_user.conf\n" in install


ROOTFS = SCRIPT.parent.parent / "rootfs"


def test_papirus_overlay_is_loaded_by_a_service(script):
    install = script._render_install_script()
    assert "systemctl enable smashbox-papirus.service" in install
    assert "dialout gpio; do" in install
    assert {"python3-gpiozero", "python3-lgpio"} <= set(script.APT_PACKAGES)
    unit = (ROOTFS / "etc/systemd/system/smashbox-papirus.service").read_text(encoding="utf-8")
    assert "ExecStart=/usr/local/sbin/smashbox-papirus start" in unit
    assert "ExecStop=/usr/local/sbin/smashbox-papirus stop" in unit
    # plymouthd must not see the e-ink panel.
    assert "After=plymouth-quit-wait.service" in unit
    for splash in ("reboot", "poweroff", "halt", "kexec"):
        assert f"plymouth-{splash}.service" in unit
    loader = ROOTFS / "usr/local/sbin/smashbox-papirus"
    assert loader.stat().st_mode & 0o111 == 0o111
    text = loader.read_text(encoding="utf-8")
    assert 'dtoverlay papirus panel="$PANEL"' in text and "PANEL=e2271cs021" in text
    assert "papirus" not in (ROOTFS / "boot/firmware/smashbox.txt").read_text(encoding="utf-8")


def test_papirus_loader_matches_the_app():
    import smashbox
    text = (ROOTFS / "usr/local/sbin/smashbox-papirus").read_text(encoding="utf-8")
    assert f"FB_NAME={smashbox.PAPIRUS_FB_NAME}" in text
    assert f"'^{smashbox.PAPIRUS_PRODUCT}'" in text


def test_papirus_framebuffer_is_accessible_to_video():
    rule = (ROOTFS / "etc/udev/rules.d/70-smashbox-papirus.rules").read_text(encoding="utf-8")
    assert 'ATTR{name}=="repaperdrmfb", GROUP="video", MODE="0660"' in rule


def test_x_adds_no_gpu_screens():
    conf = (ROOTFS / "etc/X11/xorg.conf.d/10-smashbox-no-gpu-screens.conf").read_text(
        encoding="utf-8")
    assert 'Option "AutoAddGPU" "false"' in conf


PROFILE = ROOTFS / "home/smashbox/.bash_profile"


def _fake_kiosk_commands(tmp_path, sleep="exit 0"):
    """Stand-ins for what .bash_profile runs on tty1; returns the
    environment to run it in."""
    fake = tmp_path / "bin"
    fake.mkdir()
    for name, body in (("tty", "echo /dev/tty1"), ("startx", "exit 3"),
                       ("sleep", sleep), ("clear", "exit 0")):
        (fake / name).write_text(f"#!/bin/sh\n{body}\n")
        (fake / name).chmod(0o755)
    return fake, {"PATH": f"{fake}:/usr/bin:/bin", "HOME": str(tmp_path), "TERM": "dumb"}


def test_kiosk_shell_exits_when_the_app_does(tmp_path):
    # getty respawns, and autologin restarts the app, only once the login
    # shell on tty1 exits. A profile that returns leaves a bash prompt.
    fake, env = _fake_kiosk_commands(tmp_path)
    profile = PROFILE
    done = subprocess.run(
        ["bash", "-c", f". {profile}; echo STILL-A-SHELL"],
        env=env, capture_output=True, text=True, timeout=30)
    assert "smashbox exited (rc=3)" in done.stdout
    assert "STILL-A-SHELL" not in done.stdout
    # Any other terminal gets its shell.
    (fake / "tty").write_text("#!/bin/sh\necho /dev/tty2\n")
    done = subprocess.run(
        ["bash", "-c", f". {profile}; echo STILL-A-SHELL"],
        env=env, capture_output=True, text=True, timeout=30)
    assert done.stdout == "STILL-A-SHELL\n"


def test_ctrl_c_on_the_exit_screen_leaves_no_prompt(tmp_path):
    # In an interactive bash, Ctrl+C during the profile's sleep abandons
    # the profile, the exit at its end included.
    _fake, env = _fake_kiosk_commands(tmp_path, sleep="exec /bin/sleep 2")
    pid, fd = pty.fork()
    if pid == 0:
        os.execve("/usr/bin/env", ["env", "bash", "--noprofile", "--rcfile",
                                   str(PROFILE), "-i"], env)
    out = b""

    def read_until(marker, seconds):
        nonlocal out
        end = time.monotonic() + seconds
        while marker not in out and time.monotonic() < end:
            if select.select([fd], [], [], 0.1)[0]:
                try:
                    chunk = os.read(fd, 4096)
                except OSError:  # the shell exited
                    return
                if not chunk:
                    return
                out += chunk

    try:
        read_until(b"Sleeping 60s", 10)
        assert b"Sleeping 60s" in out
        try:
            os.write(fd, b"\x03")
            time.sleep(0.3)
            os.write(fd, b"echo STILL-$((1+1))-SHELL\n")
        except OSError:
            pass
        read_until(b"STILL-2-SHELL", 5)
    finally:
        os.close(fd)
        os.waitpid(pid, 0)
    assert b"STILL-2-SHELL" not in out


def test_a_failed_unmount_fails_the_build(script, monkeypatch, tmp_path):
    # An image still mounted when it is compressed is not a clean filesystem.
    def run_sudo(cmd):
        return 1 if cmd[0] == "umount" else 0

    monkeypatch.setattr(script, "_run_sudo", run_sudo)
    monkeypatch.setattr(script, "_losetup_attach", lambda raw: (0, "/dev/loop99"))
    monkeypatch.setattr(script, "_stage_and_chroot", lambda *a: 0)
    assert script._customize(tmp_path / "raw.img", tmp_path, tmp_path / "app.py",
                             tmp_path, "pw", "DK", "0") != 0


def test_rootfs_scripts_are_executable():
    # The build copies rootfs/ with its modes, and startx, systemd and the
    # profile execute these files directly.
    scripts = [p for p in ROOTFS.rglob("*") if p.is_file() and p.read_bytes().startswith(b"#!")]
    assert scripts
    for path in scripts:
        assert path.stat().st_mode & 0o111 == 0o111, path
