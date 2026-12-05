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


ROOTFS = SCRIPT.parent.parent / "rootfs"


def test_fstab_line_matches_udev_rule(script):
    label, mountpoint, _fstype, options = script.FSTAB_LINE.split()[:4]
    assert label == "LABEL=READALONG"
    assert mountpoint == script.USB_MOUNTPOINT
    # Pulling a read-only stick cannot corrupt it; noauto leaves mounting
    # to the udev rule, nofail keeps boot going without the stick.
    assert {"ro", "noauto", "nofail"} <= set(options.split(","))
    unit = mountpoint.strip("/").replace("/", "-") + ".mount"
    rule = (ROOTFS / "etc/udev/rules.d/99-readalongbox-usb.rules").read_text(encoding="utf-8")
    assert 'ENV{ID_FS_LABEL}=="READALONG"' in rule
    assert f'ENV{{SYSTEMD_WANTS}}+="{unit}"' in rule


def test_install_script_adds_fstab_line_and_pcscd(script):
    install = script._render_install_script()
    assert script.FSTAB_LINE in install
    assert "systemctl enable pcscd.socket" in install
    for pkg in ("pcscd", "libccid", "python3-pyscard", "polkitd",
                "python3-gpiozero", "python3-lgpio",
                "python3-elgato-streamdeck", "python3-pil"):
        assert pkg in script.APT_PACKAGES
    assert "dialout gpio; do" in install


def test_kernel_nfc_driver_is_blocked():
    lines = (ROOTFS / "etc/modprobe.d/readalongbox-no-nfc.conf").read_text(
        encoding="utf-8").splitlines()
    assert "blacklist pn533_usb" in lines
    assert "install pn533_usb /bin/false" in lines


def test_polkit_allows_kiosk_user_pcsc():
    rule = (ROOTFS / "etc/polkit-1/rules.d/50-readalongbox-pcsc.rules").read_text(encoding="utf-8")
    assert 'subject.user == "readalongbox"' in rule
    assert "org.debian.pcsc-lite.access_pcsc" in rule
    assert "org.debian.pcsc-lite.access_card" in rule


def test_usb_audio_driver_is_blocked():
    lines = (ROOTFS / "etc/modprobe.d/readalongbox-no-usb-audio.conf").read_text(
        encoding="utf-8").splitlines()
    assert "blacklist snd_usb_audio" in lines
    assert "install snd_usb_audio /bin/false" in lines


def test_boot_config_drops_hdmi_audio():
    lines = (ROOTFS / "boot/firmware/readalongbox.txt").read_text(encoding="utf-8").splitlines()
    kms = [i for i, ln in enumerate(lines) if ln.startswith("dtoverlay=vc4-kms-v3d")]
    assert [lines[i] for i in kms] == ["dtoverlay=vc4-kms-v3d,noaudio"]
    # Anything after the overlay is in its parameter scope; its audio
    # parameter would re-enable HDMI audio.
    assert not [ln for ln in lines[kms[0]:] if ln.startswith("dtparam=")]


def test_jack_level_is_capped():
    import re
    start = (ROOTFS / "opt/readalongbox/start.sh").read_text(encoding="utf-8")
    levels = re.findall(r"sset PCM (-- )?(-?\d+(?:\.\d+)?)dB", start)
    assert levels and all(float(db) < 0 for _sep, db in levels)
    # Without "--", amixer reads -10dB as options and sets nothing.
    assert all(sep for sep, _db in levels)


def test_stream_deck_is_accessible_to_plugdev(script):
    rule = (ROOTFS / "etc/udev/rules.d/70-readalongbox-streamdeck.rules").read_text(
        encoding="utf-8")
    assert 'SUBSYSTEM=="usb", ATTRS{idVendor}=="0fd9", MODE="0660", GROUP="plugdev"' in rule
    assert "plugdev dialout gpio; do" in script._render_install_script()


def test_install_script_disables_cloud_init(script):
    install = script._render_install_script()
    assert "touch /etc/cloud/cloud-init.disabled" in install
    assert "systemctl mask userconfig.service" in install


def test_pi_user_gets_a_login_shell(script):
    # Pi OS already has pi, with /usr/sbin/nologin, so setting the shell
    # inside the useradd branch would not reach it.
    install = script._render_install_script()
    created = install.index("useradd --create-home --shell /bin/bash pi")
    branch_end = install.index("fi\n", created)
    assert install.index("usermod --shell /bin/bash pi\n") > branch_end
    assert "rm -f /etc/ssh/sshd_config.d/rename_user.conf\n" in install


def test_cloud_init_seeds_are_removed(script, monkeypatch, tmp_path):
    monkeypatch.setattr(script, "_run_sudo", subprocess.call)
    for name in (*script.CLOUD_INIT_SEEDS, "config.txt", "cmdline.txt"):
        (tmp_path / name).write_text("x\n")
    assert script._remove_cloud_init_seeds(tmp_path) == 0
    assert sorted(p.name for p in tmp_path.iterdir()) == ["cmdline.txt", "config.txt"]


def test_image_is_trixie():
    config = (SCRIPT.parent.parent / "configs/rpi.toml").read_text(encoding="utf-8")
    assert config.count("-raspios-trixie-arm64-lite.img.xz") == 2


def test_rootfs_scripts_are_executable():
    # The build copies rootfs/ with cp -a, so these modes are the ones in
    # the image; systemd and xinit run the scripts directly.
    scripts = [p for p in ROOTFS.rglob("*")
               if p.is_file() and p.read_bytes().startswith(b"#!")]
    assert scripts
    for path in scripts:
        assert path.stat().st_mode & 0o111 == 0o111, path


def test_papirus_overlay_is_loaded_by_a_service(script):
    assert "systemctl enable readalongbox-papirus.service" in script._render_install_script()
    unit = (ROOTFS / "etc/systemd/system/readalongbox-papirus.service").read_text(
        encoding="utf-8")
    assert "ExecStart=/usr/local/sbin/readalongbox-papirus start" in unit
    assert "ExecStop=/usr/local/sbin/readalongbox-papirus stop" in unit
    # The app opens the panel from getty@tty1; plymouthd must not see it.
    assert "Before=getty@tty1.service" in unit
    assert "After=plymouth-quit-wait.service" in unit
    for splash in ("reboot", "poweroff", "halt", "kexec"):
        assert f"plymouth-{splash}.service" in unit
    loader = (ROOTFS / "usr/local/sbin/readalongbox-papirus").read_text(encoding="utf-8")
    assert "dtoverlay papirus panel=\"$PANEL\"" in loader
    assert "PANEL=e2271cs021" in loader
    # The config.txt fragment must not load it for every box.
    assert "papirus" not in (ROOTFS / "boot/firmware/readalongbox.txt").read_text(
        encoding="utf-8")


def test_papirus_framebuffer_is_accessible_to_video():
    rule = (ROOTFS / "etc/udev/rules.d/70-readalongbox-papirus.rules").read_text(
        encoding="utf-8")
    assert 'ATTR{name}=="repaperdrmfb", GROUP="video", MODE="0660"' in rule


def test_papirus_loader_matches_the_app(script):
    import readalongbox
    loader = (ROOTFS / "usr/local/sbin/readalongbox-papirus").read_text(encoding="utf-8")
    assert f"FB_NAME={readalongbox.PAPIRUS_FB_NAME}" in loader
    assert f"'^{readalongbox.PAPIRUS_PRODUCT}'" in loader


def test_kiosk_profile_ends_the_login_shell(tmp_path):
    # getty restarts the player only when the login shell exits; a profile
    # that returns leaves a shell prompt on tty1.
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (("tty", "echo /dev/tty1"), ("startx", "exit 3"),
                       ("sleep", "exit 0"), ("clear", "exit 0")):
        (bindir / name).write_text(f"#!/bin/sh\n{body}\n")
        (bindir / name).chmod(0o755)
    profile = ROOTFS / "home/readalongbox/.bash_profile"
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(tmp_path)}
    proc = subprocess.run(["bash", "-c", f'. "{profile}"; echo RETURNED'], env=env,
                          capture_output=True, text=True, timeout=30)
    assert "readalongbox exited" in proc.stdout
    assert "RETURNED" not in proc.stdout



def test_ctrl_c_on_the_exit_screen_leaves_no_prompt(tmp_path):
    # In an interactive bash, Ctrl+C during the profile's sleep abandons
    # the profile, the exit at its end included.
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (("tty", "echo /dev/tty1"), ("startx", "exit 3"),
                       ("sleep", "exec /bin/sleep 2"), ("clear", "exit 0")):
        (bindir / name).write_text(f"#!/bin/sh\n{body}\n")
        (bindir / name).chmod(0o755)
    profile = ROOTFS / "home/readalongbox/.bash_profile"
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(tmp_path), "TERM": "dumb"}
    pid, fd = pty.fork()
    if pid == 0:
        os.execve("/usr/bin/env", ["env", "bash", "--noprofile", "--rcfile",
                                   str(profile), "-i"], env)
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
        read_until(b"Sleeping ", 10)
        assert b"Sleeping " in out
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


def _customize_with(script, monkeypatch, tmp_path, failing):
    """Run _customize with every command stubbed; those whose first words
    are in ``failing`` return 1."""
    def run_sudo(cmd):
        return 1 if " ".join(cmd[:2]) in failing or cmd[0] in failing else 0

    monkeypatch.setattr(script, "_run_sudo", run_sudo)
    monkeypatch.setattr(script, "_losetup_attach", lambda raw: (0, "/dev/loop99"))
    monkeypatch.setattr(script, "_stage_and_chroot", lambda *args: 0)
    return script._customize(tmp_path / "raw.img", tmp_path, tmp_path / "app.py", "pw", "DK", "0")


def test_customize_fails_when_the_image_stays_mounted(script, monkeypatch, tmp_path):
    assert _customize_with(script, monkeypatch, tmp_path, ()) == 0
    assert _customize_with(script, monkeypatch, tmp_path, ("umount",)) != 0


class _Interrupted(Exception):
    pass


def test_interrupted_download_is_not_cached(script, monkeypatch, tmp_path):
    def download(url, path):
        Path(path).write_bytes(b"half")
        raise _Interrupted

    monkeypatch.setattr(script, "download", download)
    source = tmp_path / "base.img.xz"
    with pytest.raises(_Interrupted):
        script._fetch_source("https://example.invalid/base.img.xz", source)
    assert not source.exists()

    def complete(url, path):
        Path(path).write_bytes(b"whole")
        return 0, path

    monkeypatch.setattr(script, "download", complete)
    assert script._fetch_source("https://example.invalid/base.img.xz", source) == 0
    assert source.read_bytes() == b"whole"
