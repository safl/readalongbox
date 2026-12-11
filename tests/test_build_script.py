# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: BSD-3-Clause

"""scripts/rpi_image_customize.py, configs/rpi.toml and the rootfs trees.

The script imports cijoe at module level; only its helpers are tested
here, so a stub stands in for it. No image is built.
"""

import importlib.util
import os
import pty
import re
import select
import struct
import subprocess
import sys
import time
import tomllib
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "rpi_image_customize.py"
CONFIG = REPO / "configs" / "rpi.toml"
ROOTFS = REPO / "rootfs"
PROFILE = ROOTFS / "home/kiosk/.bash_profile"
APP_NAMES = ("smashbox", "readalongbox")


@pytest.fixture(scope="module")
def script():
    misc = types.ModuleType("cijoe.core.misc")
    misc.download = None
    stubs = {
        "cijoe": types.ModuleType("cijoe"),
        "cijoe.core": types.ModuleType("cijoe.core"),
        "cijoe.core.misc": misc,
    }
    saved = {name: sys.modules.get(name) for name in (*stubs, "rpi_image_customize")}
    sys.modules.update(stubs)
    try:
        spec = importlib.util.spec_from_file_location("rpi_image_customize", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        # Loaded as cijoe loads it, without an entry in sys.modules.
        spec.loader.exec_module(module)
        yield module
    finally:
        for name, mod in saved.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod


def _config():
    text = CONFIG.read_text(encoding="utf-8").replace("{{ local.env.HOME }}", "/home/builder")
    return tomllib.loads(text)


@pytest.fixture(scope="module")
def apps(script):
    return {a.name: a for a in script.load_apps(_config()["kiosk"]["apps"], REPO)}


# ---------------------------------------------------------------- config


def test_config_builds_both_apps(apps):
    assert tuple(apps) == APP_NAMES
    for app in apps.values():
        assert app.gz_path == Path(f"/home/builder/system_imaging/disk/{app.name}-rpi-arm64.img.gz")
        assert app.script.name == f"{app.name}.py"


def test_load_apps_rejects_bad_entries(script, tmp_path):
    (tmp_path / "a.py").write_text("")
    good = {"script": "a.py", "gz_path": "/x/a-rpi-arm64.img.gz"}
    assert script.load_apps({"a": good}, tmp_path)[0].headless_ok is False
    for table in ({},
                  {"a": {"script": "a.py"}},
                  {"a": dict(good, script="missing.py")},
                  {"a": dict(good, rootfs="missing")},
                  {"a": dict(good, copy=[["missing", "/opt/a/x"]])},
                  {"a": dict(good, gz_path="/x/a.img")},
                  {"A b": good}):
        with pytest.raises(ValueError):
            script.load_apps(table, tmp_path)


def test_apps_share_one_version(script, apps, tmp_path):
    version = script.repo_version(list(apps.values()))
    assert re.fullmatch(r"\d+\.\d+\.\d+", version)
    other = tmp_path / "other.py"
    other.write_text('__version__ = "0.0.1"\n')
    with pytest.raises(ValueError):
        script.repo_version([*apps.values(), script.App("other", other, Path("x.img.gz"))])


def test_image_is_trixie():
    config = CONFIG.read_text(encoding="utf-8")
    assert config.count("-raspios-trixie-arm64-lite.img.xz") == 2


# ---------------------------------------------------------------- derive


def test_kiosk_defaults(script, apps):
    assert script.kiosk_defaults(apps["smashbox"]) == "KIOSK_APP=smashbox\nKIOSK_HEADLESS_OK=0\n"
    assert (script.kiosk_defaults(apps["readalongbox"])
            == "KIOSK_APP=readalongbox\nKIOSK_HEADLESS_OK=1\n")


def test_derive_configures_only_its_app(script, apps, monkeypatch):
    calls, writes = [], {}
    monkeypatch.setattr(script, "_run_sudo", lambda cmd: calls.append(cmd) or 0)
    monkeypatch.setattr(script, "_write_sudo",
                        lambda path, content, mode="0644": writes.update({str(path): content}) or 0)
    mnt = Path("/mnt")
    assert script._configure_app(mnt, apps["smashbox"], "1.2.3") == 0
    assert writes == {
        "/mnt/etc/default/kiosk": "KIOSK_APP=smashbox\nKIOSK_HEADLESS_OK=0\n",
        "/mnt/boot/firmware/KIOSK-VERSION.txt": "smashbox 1.2.3\n",
        "/mnt/opt/smashbox/VERSION": "smashbox 1.2.3\n",
    }
    assert calls == [["systemctl", "--root=/mnt", "enable", "smashbox-cpu-perf.service"]]


def test_app_units_are_enabled_only_when_derived(script, apps):
    # A package may enable its units on install, as pcscd does with
    # pcscd.socket, so the bake must disable every app's units and enable
    # none; the derive enables the app's own.
    install = script._render_install_script(list(apps.values()))
    units = [u for app in apps.values() for u in app.units]
    assert units
    disable = [line for line in install.splitlines() if line.startswith("systemctl disable")]
    assert disable == [f"systemctl disable {' '.join(units)}"]
    enables = [line for line in install.splitlines() if line.startswith("systemctl enable")]
    for unit in units:
        assert not any(unit in line for line in enables)


# ---------------------------------------------------------------- bake


def test_install_script_has_every_apps_packages_and_fstab(script, apps):
    install = script._render_install_script(list(apps.values()))
    line = next(ln for ln in install.splitlines() if ln.startswith("apt-get install"))
    for pkg in [*script.APT_PACKAGES, *(p for a in apps.values() for p in a.packages)]:
        assert f" {pkg}" in line
    for fstab in apps["readalongbox"].fstab:
        assert f"grep -qxF '{fstab}' /etc/fstab || echo '{fstab}' >> /etc/fstab" in install
        assert f"mkdir -p {fstab.split()[1]}\n" in install


def test_install_script_is_valid_bash(script, apps, tmp_path):
    path = tmp_path / "install.sh"
    path.write_text(script._render_install_script(list(apps.values())))
    proc = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
    assert proc.returncode == 0 and not proc.stderr, proc.stderr
    # A here-document whose end marker is indented runs to the end of the
    # script, so every one must close at column 0.
    assert path.read_text().count("\nCFG\n") == 2


def test_cmdline_drops_resize_and_is_quiet(script, tmp_path):
    # Pi OS's stock cmdline.txt. resize would grow the root partition over
    # the state partition on first boot.
    path = tmp_path / "cmdline.txt"
    path.write_text("console=serial0,115200 console=tty1 root=PARTUUID=7c4d7f51-02 "
                    "rootfstype=ext4 fsck.repair=yes rootwait resize\n")
    subprocess.run(["sed", "-i", "-E", *script.CMDLINE_SED, str(path)], check=True)
    assert path.read_text() == (
        "console=serial0,115200 console=tty1 root=PARTUUID=7c4d7f51-02 "
        f"rootfstype=ext4 fsck.repair=yes rootwait {script.QUIET_CMDLINE}\n")


def test_bake_makes_the_state_partition(script, monkeypatch, tmp_path):
    rc, calls = _with_image_calls(script, monkeypatch, tmp_path, ())
    assert rc == 0
    start = f"-{script.STATE_MIB}MiB"
    assert calls[:5] == [
        ["parted", "--script", "--", "/dev/loop99", "resizepart", "2", start],
        ["e2fsck", "-fy", "/dev/loop99p2"],
        ["resize2fs", "/dev/loop99p2"],
        ["parted", "--script", "--", "/dev/loop99", "mkpart", "primary", "ext4", start, "100%"],
        ["mkfs.ext4", "-q", "-F", "-L", script.STATE_LABEL, "/dev/loop99p3"],
    ]


def test_install_script_mounts_the_state_partition(script):
    install = script._render_install_script([])
    line = script.STATE_FSTAB
    assert line.split()[:3] == [f"LABEL={script.STATE_LABEL}", script.STATE_DIR, "ext4"]
    assert f"grep -qxF '{line}' /etc/fstab || echo '{line}' >> /etc/fstab" in install
    assert f"mkdir -p {script.STATE_DIR}\n" in install
    # The mount point belongs to root until tmpfiles hands it to kiosk.
    tmpfiles = (ROOTFS / "etc/tmpfiles.d/kiosk-state.conf").read_text(encoding="utf-8")
    assert f"d {script.STATE_DIR} 0755 kiosk kiosk -" in tmpfiles
    assert f'state="${{KIOSK_STATE:-{script.STATE_DIR}}}"' in PROFILE.read_text(encoding="utf-8")


def test_install_script_puts_overlayroot_in_the_initramfs(script):
    install = script._render_install_script([])
    assert "overlayroot" in script.APT_PACKAGES
    assert "systemctl enable kiosk-readonly.service" in install
    # MODULES=dep in the build's chroot picks the x86 build host's modules.
    conf = (ROOTFS / "etc/initramfs-tools/conf.d/kiosk-modules.conf").read_text(encoding="utf-8")
    assert "\nMODULES=most\n" in conf
    # The build fails when an initramfs the Pi boots lacks overlayroot.
    for initramfs in ("initramfs8", "initramfs_2712"):
        # grep -q would end the pipe early, and pipefail fail the build.
        assert f"lsinitramfs /boot/firmware/{initramfs} | grep overlayroot >/dev/null" in install


def test_fstab_line_matches_udev_rule(apps):
    label, mountpoint, _fstype, options = apps["readalongbox"].fstab[0].split()[:4]
    assert label == "LABEL=READALONG"
    # Pulling a read-only stick cannot corrupt it; noauto leaves mounting
    # to the udev rule, nofail keeps boot going without the stick.
    assert {"ro", "noauto", "nofail"} <= set(options.split(","))
    unit = mountpoint.strip("/").replace("/", "-") + ".mount"
    rule = (apps["readalongbox"].rootfs / "etc/udev/rules.d/99-readalongbox-usb.rules").read_text(
        encoding="utf-8")
    assert 'ENV{ID_FS_LABEL}=="READALONG"' in rule
    assert f'ENV{{SYSTEMD_WANTS}}+="{unit}"' in rule


def test_kiosk_user_groups(script):
    install = script._render_install_script([])
    assert f"for g in {script.KIOSK_GROUPS}; do" in install
    # video: the PaPiRus framebuffer; plugdev: the Stream Deck; gpio: buttons.
    assert {"video", "plugdev", "gpio", "audio", "input"} <= set(script.KIOSK_GROUPS.split())


def test_install_script_disables_cloud_init(script):
    install = script._render_install_script([])
    assert "touch /etc/cloud/cloud-init.disabled" in install
    assert ("systemctl mask userconfig.service\n"
            'test "$(readlink /etc/systemd/system/userconfig.service)" = /dev/null\n') in install


def test_pi_user_gets_a_login_shell(script):
    # Pi OS already has pi, with /usr/sbin/nologin, so setting the shell
    # inside the useradd branch would not reach it.
    install = script._render_install_script([])
    created = install.index("useradd --create-home --shell /bin/bash pi")
    branch_end = install.index("fi\n", created)
    assert install.index("usermod --shell /bin/bash pi\n") > branch_end
    assert "rm -f /etc/ssh/sshd_config.d/rename_user.conf\n" in install


def test_autologin_is_the_kiosk_user(script):
    conf = (ROOTFS / "etc/systemd/system/getty@tty1.service.d/autologin.conf").read_text()
    assert "--autologin kiosk " in conf
    assert "grep -q -- '--autologin kiosk'" in script._render_install_script([])


def test_cloud_init_seeds_are_removed(script, monkeypatch, tmp_path):
    monkeypatch.setattr(script, "_run_sudo", subprocess.call)
    for name in (*script.CLOUD_INIT_SEEDS, "config.txt", "cmdline.txt"):
        (tmp_path / name).write_text("x\n")
    assert script._remove_cloud_init_seeds(tmp_path) == 0
    assert sorted(p.name for p in tmp_path.iterdir()) == ["cmdline.txt", "config.txt"]


def _with_image_calls(script, monkeypatch, tmp_path, failing, work=lambda mnt: 0):
    """Run _with_image with every command stubbed; those whose first words
    are in ``failing`` return 1. Returns the rc and the commands run."""
    calls = []

    def run_sudo(cmd):
        calls.append(cmd)
        return 1 if " ".join(cmd[:2]) in failing or cmd[0] in failing else 0

    monkeypatch.setattr(script, "_run_sudo", run_sudo)
    monkeypatch.setattr(script, "_losetup_attach", lambda raw: (0, "/dev/loop99"))
    monkeypatch.setattr(script, "MOUNT_DIR", tmp_path / "mnt")
    return script._with_image(tmp_path / "raw.img", work, grow=True), calls


def test_a_failed_unmount_fails_the_build(script, monkeypatch, tmp_path):
    assert _with_image_calls(script, monkeypatch, tmp_path, ())[0] == 0
    assert _with_image_calls(script, monkeypatch, tmp_path, ("umount",))[0] != 0


def test_a_failed_boot_mount_unmounts_the_root(script, monkeypatch, tmp_path):
    boot = str(tmp_path / "mnt/boot/firmware")
    rc, calls = _with_image_calls(script, monkeypatch, tmp_path, ("mount /dev/loop99p1",))
    assert rc != 0
    assert ["umount", str(tmp_path / "mnt")] in calls
    assert ["umount", boot] not in calls
    assert calls[-1] == ["losetup", "--detach", "/dev/loop99"]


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


# ---------------------------------------------------------------- qemu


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


# ---------------------------------------------------------------- rootfs


def test_shared_rootfs_names_no_app():
    # Anything app-specific belongs in apps/<app>/rootfs.
    for path in ROOTFS.rglob("*"):
        assert not any(name in str(path.relative_to(ROOTFS)) for name in APP_NAMES), path
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            assert not any(name in text for name in APP_NAMES), path


@pytest.mark.parametrize("tree", [ROOTFS, *(REPO / "apps" / n / "rootfs" for n in APP_NAMES)])
def test_rootfs_scripts_are_executable(tree):
    # The build copies the trees with their modes; systemd, xinit and the
    # profile run the scripts directly.
    scripts = [p for p in tree.rglob("*") if p.is_file() and p.read_bytes().startswith(b"#!")]
    assert scripts
    for path in scripts:
        assert path.stat().st_mode & 0o111 == 0o111, path


@pytest.mark.parametrize("name", APP_NAMES)
def test_each_app_has_a_start_script(apps, name):
    start = apps[name].rootfs / f"opt/{name}/start.sh"
    assert start.stat().st_mode & 0o111
    assert f"python3 /opt/{name}/{name}.py" in start.read_text(encoding="utf-8")


@pytest.mark.parametrize("name", APP_NAMES)
def test_jack_level_is_capped(apps, name):
    start = (apps[name].rootfs / f"opt/{name}/start.sh").read_text(encoding="utf-8")
    levels = re.findall(r"sset PCM (-- )?(-?\d+(?:\.\d+)?)dB", start)
    # Above 0 dB the jack amplifies, and may distort.
    assert levels and all(float(db) <= 0 for _sep, db in levels)
    # Without "--", amixer reads -10dB as options and sets nothing.
    assert all(sep for sep, _db in levels)


def test_readalongbox_leaves_the_volume_to_the_app():
    # The app's volume keys set the level below the jack's 0 dB.
    start = (REPO / "apps/readalongbox/rootfs/opt/readalongbox/start.sh").read_text()
    assert "sset PCM -- 0dB" in start


def test_readalongbox_start_passes_headless_on():
    start = (REPO / "apps/readalongbox/rootfs/opt/readalongbox/start.sh").read_text()
    assert 'export READALONGBOX_HEADLESS="${KIOSK_HEADLESS:-0}"' in start


def test_kernel_nfc_driver_is_blocked(apps):
    lines = (apps["readalongbox"].rootfs / "etc/modprobe.d/readalongbox-no-nfc.conf").read_text(
        encoding="utf-8").splitlines()
    assert "blacklist pn533_usb" in lines
    assert "install pn533_usb /bin/false" in lines


def test_polkit_allows_kiosk_user_pcsc(apps):
    rule = (apps["readalongbox"].rootfs / "etc/polkit-1/rules.d/50-readalongbox-pcsc.rules"
            ).read_text(encoding="utf-8")
    assert 'subject.user == "kiosk"' in rule
    assert "org.debian.pcsc-lite.access_pcsc" in rule
    assert "org.debian.pcsc-lite.access_card" in rule


def test_stream_deck_is_accessible_to_plugdev(apps):
    rule = (apps["readalongbox"].rootfs / "etc/udev/rules.d/70-readalongbox-streamdeck.rules"
            ).read_text(encoding="utf-8")
    assert 'SUBSYSTEM=="usb", ATTRS{idVendor}=="0fd9", MODE="0660", GROUP="plugdev"' in rule


def test_usb_audio_driver_is_blocked():
    lines = (ROOTFS / "etc/modprobe.d/kiosk-no-usb-audio.conf").read_text(
        encoding="utf-8").splitlines()
    assert "blacklist snd_usb_audio" in lines
    assert "install snd_usb_audio /bin/false" in lines


def test_boot_config_drops_hdmi_audio():
    lines = (ROOTFS / "boot/firmware/kiosk.txt").read_text(encoding="utf-8").splitlines()
    kms = [i for i, ln in enumerate(lines) if ln.startswith("dtoverlay=vc4-kms-v3d")]
    assert [lines[i] for i in kms] == ["dtoverlay=vc4-kms-v3d,noaudio"]
    # Anything after the overlay is in its parameter scope; its audio
    # parameter would re-enable HDMI audio.
    assert not [ln for ln in lines[kms[0]:] if ln.startswith("dtparam=")]


def test_x_adds_no_gpu_screens():
    conf = (ROOTFS / "etc/X11/xorg.conf.d/10-kiosk-no-gpu-screens.conf").read_text(
        encoding="utf-8")
    assert 'Option "AutoAddGPU" "false"' in conf


def test_papirus_overlay_is_loaded_by_a_service(script):
    install = script._render_install_script([])
    assert "systemctl enable kiosk-papirus.service" in install
    assert "systemctl enable kiosk-wifi-unblock.service" in install
    unit = (ROOTFS / "etc/systemd/system/kiosk-papirus.service").read_text(encoding="utf-8")
    assert "ExecStart=/usr/local/sbin/kiosk-papirus start" in unit
    assert "ExecStop=/usr/local/sbin/kiosk-papirus stop" in unit
    # The app opens the panel from getty@tty1; plymouthd must not see it.
    assert "Before=getty@tty1.service" in unit
    assert "After=plymouth-quit-wait.service" in unit
    for splash in ("reboot", "poweroff", "halt", "kexec"):
        assert f"plymouth-{splash}.service" in unit
    loader = (ROOTFS / "usr/local/sbin/kiosk-papirus").read_text(encoding="utf-8")
    assert "dtoverlay papirus panel=\"$PANEL\"" in loader
    assert "PANEL=e2271cs021" in loader
    # The config.txt fragment must not load it for every box.
    assert "papirus" not in (ROOTFS / "boot/firmware/kiosk.txt").read_text(encoding="utf-8")


def test_papirus_framebuffer_is_accessible_to_video():
    rule = (ROOTFS / "etc/udev/rules.d/70-kiosk-papirus.rules").read_text(encoding="utf-8")
    assert 'ATTR{name}=="repaperdrmfb", GROUP="video", MODE="0660"' in rule


def test_papirus_card_is_kept_off_xorgs_seat():
    # On seat0, Xorg takes the panel's DRM card through logind at start,
    # and the kernel does not draw on the panel while logind holds master.
    rule = (ROOTFS / "etc/udev/rules.d/70-kiosk-papirus.rules").read_text(encoding="utf-8")
    line = next(r for r in rule.splitlines() if 'DRIVERS=="repaper"' in r)
    assert 'SUBSYSTEM=="drm"' in line and 'KERNEL=="card[0-9]*"' in line
    seat = line.split('ENV{ID_SEAT}="')[1].split('"')[0]
    assert seat != "seat0" and re.fullmatch(r"seat[A-Za-z0-9_-]+", seat)


@pytest.mark.parametrize("name", APP_NAMES)
def test_papirus_loader_matches_the_app(name):
    app = __import__(name)
    loader = (ROOTFS / "usr/local/sbin/kiosk-papirus").read_text(encoding="utf-8")
    assert f"FB_NAME={app.PAPIRUS_FB_NAME}" in loader
    assert f"'^{app.PAPIRUS_PRODUCT}'" in loader


def test_wifi_country_file_matches_the_script():
    loader = (ROOTFS / "usr/local/sbin/kiosk-wifi-unblock").read_text(encoding="utf-8")
    assert "COUNTRY_FILE=/etc/default/kiosk-wifi" in loader
    assert '"etc/default/kiosk-wifi"' in SCRIPT.read_text(encoding="utf-8")


def _readonly(tmp_path, *args):
    """Run kiosk-readonly on a copy of Pi OS's cmdline.txt and fstab, with
    a mount that does nothing."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    for name in ("mount", "sync"):
        (bindir / name).write_text("#!/bin/sh\nexit 0\n")
        (bindir / name).chmod(0o755)
    cmdline, fstab = tmp_path / "cmdline.txt", tmp_path / "fstab"
    if not cmdline.exists():
        cmdline.write_text("console=tty1 root=PARTUUID=7c4d7f51-02 rootwait quiet\n")
        fstab.write_text(
            "proc            /proc           proc    defaults          0       0\n"
            "PARTUUID=7c4d7f51-01  /boot/firmware  vfat    defaults          0       2\n"
            "PARTUUID=7c4d7f51-02  /               ext4    defaults,noatime  0       1\n")
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "KIOSK_CMDLINE": str(cmdline),
           "KIOSK_FSTAB": str(fstab)}
    proc = subprocess.run([str(ROOTFS / "usr/local/sbin/kiosk-readonly"), *args], env=env,
                          capture_output=True, text=True, timeout=30)
    return proc, cmdline.read_text(), fstab.read_text()


def test_readonly_root_is_turned_on_and_off(tmp_path):
    proc, cmdline, fstab = _readonly(tmp_path, "enable")
    assert proc.returncode == 0, proc.stderr
    assert cmdline == "overlayroot=tmpfs:recurse=0 console=tty1 root=PARTUUID=7c4d7f51-02 " \
                      "rootwait quiet\n"
    assert "PARTUUID=7c4d7f51-01  /boot/firmware  vfat    defaults,ro          0       2\n" in fstab
    assert "/               ext4    defaults,noatime  0" in fstab
    assert _readonly(tmp_path, "enable")[1:] == (cmdline, fstab)

    proc, cmdline, fstab_after = _readonly(tmp_path, "disable")
    assert proc.returncode == 0, proc.stderr
    assert cmdline == "console=tty1 root=PARTUUID=7c4d7f51-02 rootwait quiet\n"
    assert fstab_after == fstab
    assert _readonly(tmp_path)[0].returncode == 2


def test_readonly_root_is_turned_on_once_after_first_boot(script):
    unit = (ROOTFS / "etc/systemd/system/kiosk-readonly.service").read_text(encoding="utf-8")
    assert "ExecStart=/usr/local/sbin/kiosk-readonly enable" in unit
    assert "ExecStartPost=/usr/bin/systemctl disable kiosk-readonly.service" in unit
    assert "ExecStartPost=/usr/bin/systemctl --no-block reboot" in unit
    after = next(ln for ln in unit.splitlines() if ln.startswith("After="))
    for dep in ("first-boot-complete.target", "regenerate_ssh_host_keys.service",
                "systemd-machine-id-commit.service"):
        assert dep in after
    assert "Before=getty@tty1.service" in unit
    # recurse=0: overlayroot would otherwise put a tmpfs over the state
    # partition and the books stick too.
    loader = (ROOTFS / "usr/local/sbin/kiosk-readonly").read_text(encoding="utf-8")
    assert "TOKEN=overlayroot=tmpfs:recurse=0\n" in loader


# ---------------------------------------------------------------- kiosk profile


def _fake_kiosk(tmp_path, app="", headless_ok=0, sleep="exit 0"):
    """Stand-ins for what .bash_profile runs on tty1, and the environment
    to run it in. startx records its arguments in ``startx.args``."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (("tty", "echo /dev/tty1"),
                       ("startx", f'echo "$@" > {tmp_path}/startx.args; exit 3'),
                       ("sleep", sleep), ("clear", "exit 0")):
        (bindir / name).write_text(f"#!/bin/sh\n{body}\n")
        (bindir / name).chmod(0o755)
    conf = tmp_path / "kiosk"
    conf.write_text(f"KIOSK_APP={app}\nKIOSK_HEADLESS_OK={headless_ok}\n" if app else "")
    return {"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(tmp_path), "TERM": "dumb",
            "KIOSK_CONF": str(conf)}


def _source_profile(env):
    return subprocess.run(["bash", "-c", f'. "{PROFILE}"; echo STILL-A-SHELL'], env=env,
                          capture_output=True, text=True, timeout=30)


def test_kiosk_profile_starts_the_app_and_exits(tmp_path):
    # getty respawns, and autologin restarts the app, only once the login
    # shell on tty1 exits. A profile that returns leaves a bash prompt.
    proc = _source_profile(_fake_kiosk(tmp_path, "smashbox"))
    assert "smashbox exited (rc=3)" in proc.stdout
    assert "STILL-A-SHELL" not in proc.stdout
    assert (tmp_path / "startx.args").read_text() == "/opt/smashbox/start.sh -- vt1 -nocursor\n"


def test_kiosk_profile_keeps_app_state_on_the_state_partition(tmp_path):
    env = _fake_kiosk(tmp_path, "smashbox")
    (tmp_path / "bin/startx").write_text(
        f'#!/bin/sh\necho "$XDG_STATE_HOME" > {tmp_path}/state\n')
    state = tmp_path / "state-partition"
    env["KIOSK_STATE"] = str(state)
    _source_profile(env)
    assert (tmp_path / "state").read_text() == "\n"
    state.mkdir()
    _source_profile(env)
    assert (tmp_path / "state").read_text() == f"{state}\n"


@pytest.mark.skipif(any(Path("/sys/class/drm").glob("card*-HDMI-A-*")),
                    reason="this host has HDMI connectors")
def test_kiosk_profile_runs_a_headless_app_without_x(tmp_path):
    proc = _source_profile(_fake_kiosk(tmp_path, "readalongbox", headless_ok=1))
    # /opt/readalongbox/start.sh does not exist on the test host.
    assert "readalongbox exited (rc=127)" in proc.stdout
    assert not (tmp_path / "startx.args").exists()


def test_kiosk_profile_without_an_app(tmp_path):
    proc = _source_profile(_fake_kiosk(tmp_path))
    assert "No KIOSK_APP" in proc.stdout
    assert "STILL-A-SHELL" not in proc.stdout
    assert not (tmp_path / "startx.args").exists()


def test_kiosk_profile_leaves_other_ttys_a_shell(tmp_path):
    env = _fake_kiosk(tmp_path, "smashbox")
    (tmp_path / "bin/tty").write_text("#!/bin/sh\necho /dev/tty2\n")
    assert _source_profile(env).stdout == "STILL-A-SHELL\n"


def test_ctrl_c_on_the_exit_screen_leaves_no_prompt(tmp_path):
    # In an interactive bash, Ctrl+C during the profile's sleep abandons
    # the profile, the exit at its end included.
    env = _fake_kiosk(tmp_path, "smashbox", sleep="exec /bin/sleep 2")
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
