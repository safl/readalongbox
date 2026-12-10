# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: BSD-3-Clause

"""
Bake Raspberry Pi OS Lite arm64 into kiosk images, one per app
==============================================================

One bake holds every app in the ``kiosk.apps`` table of the config; each
app is then derived from the baked image as its own flashable image.

Bake, into ``disk.raw_path``:

1. Download the upstream Pi OS Lite arm64 ``.img.xz`` (cached under
   ``~/system_imaging/cloud/``).
2. Decompress + grow the raw image to ``disk.target_size_gib``.
3. ``losetup --partscan`` the raw image; ``parted resizepart`` p2 to
   fill the new space but ``STATE_MIB``; ``e2fsck`` + ``resize2fs`` on
   the rootfs; ``mkfs.ext4`` a state partition p3 in the rest.
4. Mount root + ``boot/firmware``.
5. Copy the shared ``rootfs/`` overlay (autologin getty, the kiosk
   user's ``.bash_profile``, the PaPiRus loader, wifi unblock, the X
   config), then each app's overlay, its script as
   ``/opt/<app>/<app>.py`` and the trees in its ``copy`` list.
6. Boot-partition housekeeping (idempotent):
     * comment out the stock ``vc4-kms-v3d`` overlay and append the HDMI
       and audio fragment to ``config.txt`` with begin/end markers.
     * drop ``resize`` from ``cmdline.txt`` and append quiet/plymouth
       flags.
     * ``touch ssh`` to enable sshd at first boot.
     * remove the cloud-init seed files (``CLOUD_INIT_SEEDS``); the
       install script disables cloud-init.
7. Generate the ``pi`` user password hash on the host via
   ``openssl passwd -6`` and hand it to the chroot via ``/tmp/pi-creds``.
8. Bind-mount ``/proc /sys /dev``, drop a static ``qemu-aarch64`` into
   the chroot, then ``chroot`` in and run the install script: apt
   packages for the base and every app, the ``kiosk`` autologin user,
   the ``pi`` rescue user, the state partition's and the apps' fstab
   lines, cloud-init disabled, the shared units enabled, overlayroot in
   the initramfs, image slimming. ``kiosk-readonly.service`` turns the
   read-only root on at first boot.
9. Zero the free space and tear down.

Derive, per app, into ``<gz_path>`` without the ``.gz``:

1. Copy the baked image and mount it.
2. Write ``/etc/default/kiosk``, which names the app the kiosk user's
   ``.bash_profile`` starts, enable the app's ``units`` with the host's
   ``systemctl --root``, and write the version markers.
3. Unmount, gzip, write a sha256 manifest, remove the raw copy.

Build-host requirements:
    amd64 Linux with ``binfmt_misc`` + a static ``qemu-aarch64``
    (``qemu-user-static``, or ``qemu-user-binfmt`` on Ubuntu 26.04+),
    passwordless sudo, ``losetup parted e2fsprogs xz-utils gzip
    openssl curl systemctl``.

Retargetable: False
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import logging as log
import re
import shutil
import subprocess
import textwrap
from argparse import ArgumentParser
from pathlib import Path
from typing import NamedTuple

from cijoe.core.misc import download

IMAGE_NAME = "kiosk-rpi-arm64"
MOUNT_DIR = Path("/tmp/kiosk-rpi-mnt")

# Apt packages every image gets; each app adds its own ``packages``.
APT_PACKAGES = (
    "xserver-xorg-core",
    "xserver-xorg-input-libinput",
    "xinit",
    "x11-xserver-utils",
    "xserver-xorg-video-fbdev",
    "xserver-xorg-video-modesetting",
    "unclutter",
    "sudo",
    "python3-pygame",
    "python3-gpiozero",
    "python3-lgpio",
    "fonts-dejavu-core",
    "ca-certificates",
    "less",
    "network-manager",
    "rfkill",
    "iw",
    "wireless-regdb",
    "plymouth",
    "plymouth-themes",
    "overlayroot",
)

# Groups of the kiosk user: input devices, sound, GPU, the PaPiRus
# framebuffer (video), the Stream Deck (plugdev), GPIO.
KIOSK_GROUPS = "audio video render input tty plugdev dialout gpio"

# Quiet-boot cmdline append. The ``kiosk-quiet`` sentinel is what we grep
# for to keep ``_edit_cmdline`` idempotent.
QUIET_CMDLINE = (
    "quiet loglevel=0 vt.global_cursor_default=0 logo.nologo "
    "systemd.show_status=0 splash plymouth.ignore-serial-consoles "
    "kiosk-quiet"
)

# sed expressions for cmdline.txt: drop ``resize``, which on first boot
# grows the root partition to the end of the SD card, where the state
# partition is, and append QUIET_CMDLINE.
CMDLINE_SED = (
    "-e", r"s/(^|[[:space:]])resize([[:space:]]|$)/\1\2/",
    "-e", "s/[[:space:]]+/ /g",
    "-e", f"s|[[:space:]]*$| {QUIET_CMDLINE}|",
)

# The partition after the root filesystem, mounted read-write at
# STATE_DIR, for what the apps must remember while the root filesystem
# is read-only. ext4 with a journal for the data as well, since the box
# is stopped by pulling the plug.
STATE_LABEL = "KIOSKSTATE"
STATE_MIB = 64
STATE_DIR = "/var/lib/kiosk"
STATE_FSTAB = f"LABEL={STATE_LABEL} {STATE_DIR} ext4 defaults,noatime,data=journal,nofail 0 2"

# Pi OS Trixie configures first boot with cloud-init from these files on
# the boot partition. Its default config would lock the password of the
# ``pi`` user the build creates and set the hostname, so the build
# disables cloud-init and removes the seeds, which would have no effect.
CLOUD_INIT_SEEDS = ("user-data", "meta-data", "network-config")

_NAME_RE = re.compile(r"^[a-z][a-z0-9-]*$")


class App(NamedTuple):
    """One entry of the ``kiosk.apps`` config table. A NamedTuple rather
    than a dataclass, because cijoe loads this script without an entry in
    sys.modules, which dataclasses need."""

    name: str
    script: Path
    gz_path: Path
    rootfs: Path | None = None
    copy: tuple[tuple[Path, str], ...] = ()
    packages: tuple[str, ...] = ()
    fstab: tuple[str, ...] = ()
    units: tuple[str, ...] = ()
    headless_ok: bool = False


def load_apps(table: dict, repo_root: Path) -> list[App]:
    """The apps of the ``kiosk.apps`` table; raises ValueError naming the
    first entry that is incomplete or points at a missing file."""
    if not table:
        raise ValueError("kiosk.apps is empty")
    apps = []
    for name, conf in table.items():
        if not _NAME_RE.match(name):
            raise ValueError(f"kiosk.apps.{name}: not a valid app name")
        for key in ("script", "gz_path"):
            if key not in conf:
                raise ValueError(f"kiosk.apps.{name}: {key} is missing")
        app = App(
            name=name,
            script=repo_root / conf["script"],
            gz_path=Path(conf["gz_path"]),
            rootfs=repo_root / conf["rootfs"] if "rootfs" in conf else None,
            copy=tuple((repo_root / src, dst) for src, dst in conf.get("copy", [])),
            packages=tuple(conf.get("packages", [])),
            fstab=tuple(conf.get("fstab", [])),
            units=tuple(conf.get("units", [])),
            headless_ok=bool(conf.get("headless_ok", False)),
        )
        for path in [app.script, *([app.rootfs] if app.rootfs else []),
                     *(src for src, _dst in app.copy)]:
            if not path.exists():
                raise ValueError(f"kiosk.apps.{name}: {path} does not exist")
        if not app.gz_path.name.endswith(".img.gz"):
            raise ValueError(f"kiosk.apps.{name}: gz_path must end in .img.gz")
        apps.append(app)
    return apps


def add_args(parser: ArgumentParser):
    del parser  # no flags; signature kept for cijoe consistency


def main(args, cijoe):
    del args

    images = cijoe.getconf("system-imaging.images", {})
    image = images.get(IMAGE_NAME)
    if not image:
        log.error(f"Image {IMAGE_NAME!r} not found in cijoe config")
        return errno.EINVAL

    kiosk = cijoe.getconf("kiosk", {})
    pi_password = kiosk.get("pi_password", "kiosk")
    wifi_country = kiosk.get("wifi_country", "DK")

    repo_root = Path.cwd()
    rootfs_dir = repo_root / "rootfs"
    if not rootfs_dir.exists():
        log.error(f"Missing rootfs overlay tree: {rootfs_dir}")
        return errno.ENOENT
    try:
        apps = load_apps(kiosk.get("apps", {}), repo_root)
        version = repo_version(apps)
    except ValueError as e:
        log.error(str(e))
        return errno.EINVAL
    log.info(f"Building kiosk v{version}: {', '.join(a.name for a in apps)}")

    source_url = image["source"]["url"]
    source_path = Path(image["source"]["path"])
    raw_path = Path(image["disk"]["raw_path"])
    target_size_gib = int(image["disk"]["target_size_gib"])
    gzip_level = int(image["publish"].get("gzip_level", 9))

    # 1. Download (cached).
    if not source_path.exists():
        source_path.parent.mkdir(parents=True, exist_ok=True)
        log.info(f"Downloading {source_url} -> {source_path}")
        err = _fetch_source(source_url, source_path)
        if err:
            log.error(f"Download failed: {source_url}")
            return err

    # 2. Decompress + grow.
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    if raw_path.exists():
        raw_path.unlink()
    log.info(f"Decompressing {source_path} -> {raw_path}")
    if (
        _run(["xz", "--decompress", "--keep", "--stdout", str(source_path)],
             stdout_path=raw_path)
        != 0
    ):
        return errno.EIO
    log.info(f"Growing {raw_path} to {target_size_gib} GiB")
    if _run(["truncate", "--size", f"{target_size_gib}G", str(raw_path)]) != 0:
        return errno.EIO

    # 3-9. Bake every app into the one image.
    rc = _with_image(
        raw_path,
        lambda mnt: _stage_and_chroot(mnt, rootfs_dir, apps, pi_password, wifi_country),
        grow=True,
    )
    if rc != 0:
        return rc

    # Derive one image per app.
    published = []
    for app in apps:
        rc = _derive(raw_path, app, version, gzip_level)
        if rc != 0:
            log.error(f"derive {app.name} failed")
            return rc
        published.append(app.gz_path)

    # Final summary, framed so it survives cijoe's verbose monitor output.
    log.info("")
    log.info("=" * 66)
    log.info(f" Images ready to flash, kiosk v{version}")
    log.info("=" * 66)
    for gz_path in published:
        gz_size_mb = gz_path.stat().st_size / (1024 * 1024)
        log.info(f"  {gz_path}  ({gz_size_mb:.0f} MiB)")
    log.info("")
    log.info("Flash hints:")
    log.info("  rpi-imager; point at the .img.gz")
    log.info("  gzip -dc <image>.img.gz | sudo dd of=/dev/sdX bs=4M conv=fsync status=progress")
    log.info("=" * 66)
    return 0


def repo_version(apps: list[App]) -> str:
    """The one version every app's ``__version__`` states; raises
    ValueError when they differ or one has none, since both images are
    released under one tag."""
    versions = {a.name: _extract_app_version(a.script) for a in apps}
    if "unknown" in versions.values() or len(set(versions.values())) != 1:
        raise ValueError(f"the apps' __version__ differ or are missing: {versions}")
    return next(iter(versions.values()))


def kiosk_defaults(app: App) -> str:
    """Contents of ``/etc/default/kiosk`` in the image derived for ``app``."""
    return (f"KIOSK_APP={app.name}\n"
            f"KIOSK_HEADLESS_OK={1 if app.headless_ok else 0}\n")


# ---------------------------------------------------------------------
def _fetch_source(url: str, path: Path) -> int:
    """Download ``url`` to ``path``. The download goes to a ``.part`` file
    that is renamed when complete, because main() takes an existing
    ``path`` as the cached image."""
    part = path.with_name(path.name + ".part")
    try:
        err, _ = download(url, part)
        if err:
            return err
        part.replace(path)
    finally:
        part.unlink(missing_ok=True)
    return 0


def _with_image(raw_path: Path, work, grow: bool = False) -> int:
    """Attach ``raw_path``, optionally grow its root partition, mount root
    and the boot partition at MOUNT_DIR, run ``work(MOUNT_DIR)`` and tear
    everything down. A failed unmount fails the call, because the image
    file may lack writes the mounted filesystem holds."""
    rc, loop = _losetup_attach(raw_path)
    if rc != 0:
        return rc
    try:
        if grow:
            rc = _grow_rootfs(loop)
            if rc != 0:
                return rc
        mnt = MOUNT_DIR
        mounted: list[Path] = []
        mnt.mkdir(exist_ok=True)
        try:
            if _run_sudo(["mount", f"{loop}p2", str(mnt)]) != 0:
                return errno.EIO
            mounted.append(mnt)
            boot_mnt = mnt / "boot" / "firmware"
            if _run_sudo(["mkdir", "-p", str(boot_mnt)]) != 0:
                return errno.EIO
            if _run_sudo(["mount", f"{loop}p1", str(boot_mnt)]) != 0:
                return errno.EIO
            mounted.append(boot_mnt)
            rc = work(mnt)
        finally:
            still_mounted = [str(m) for m in reversed(mounted)
                             if _run_sudo(["umount", str(m)]) != 0]
            with contextlib.suppress(OSError):
                mnt.rmdir()
        if rc == 0 and still_mounted:
            log.error(f"umount failed: {', '.join(still_mounted)}")
            return errno.EIO
        return rc
    finally:
        _run_sudo(["losetup", "--detach", loop])


def _grow_rootfs(loop: str) -> int:
    """Pi OS Lite ships a ~512 MiB FAT boot partition (p1) and a small
    ext4 rootfs (p2). Grow p2 to fill the truncated space but the last
    STATE_MIB, resize the filesystem, and make the state partition (p3)
    in the rest."""
    log.info(f"Growing rootfs partition on {loop}p2")
    state_start = f"-{STATE_MIB}MiB"
    if _run_sudo(["parted", "--script", "--", loop, "resizepart", "2", state_start]) != 0:
        return errno.EIO
    # e2fsck rc=1 means "fs errors found and corrected", which is
    # fine after a partition resize.
    if _run_sudo(["e2fsck", "-fy", f"{loop}p2"]) not in (0, 1):
        return errno.EIO
    if _run_sudo(["resize2fs", f"{loop}p2"]) != 0:
        return errno.EIO
    log.info(f"Making the state partition {loop}p3")
    if _run_sudo(["parted", "--script", "--", loop,
                  "mkpart", "primary", "ext4", state_start, "100%"]) != 0:
        return errno.EIO
    if _run_sudo(["mkfs.ext4", "-q", "-F", "-L", STATE_LABEL, f"{loop}p3"]) != 0:
        return errno.EIO
    return 0


def _derive(base_raw: Path, app: App, version: str, gzip_level: int) -> int:
    """Copy the baked image, configure it for ``app``, and publish it as
    ``app.gz_path`` with a sha256 manifest."""
    raw_path = app.gz_path.with_suffix("")
    log.info(f"Deriving {app.name} from {base_raw} -> {raw_path}")
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    if _run(["cp", "--sparse=always", str(base_raw), str(raw_path)]) != 0:
        return errno.EIO
    try:
        rc = _with_image(raw_path, lambda mnt: _configure_app(mnt, app, version))
        if rc != 0:
            return rc
        log.info(f"Compressing {raw_path} -> {app.gz_path} (gzip -{gzip_level})")
        app.gz_path.unlink(missing_ok=True)
        if _run_shell(f"gzip -{gzip_level} -c {raw_path} > {app.gz_path}") != 0:
            return errno.EIO
        sha256_path = app.gz_path.with_suffix(app.gz_path.suffix + ".sha256")
        sha256_path.write_text(f"{_sha256(app.gz_path)}  {app.gz_path.name}\n")
        log.info(f"sha256 -> {sha256_path}")
        return 0
    finally:
        raw_path.unlink(missing_ok=True)


def _configure_app(mnt: Path, app: App, version: str) -> int:
    """Turn the mounted baked image into ``app``'s image."""
    rc = _write_sudo(mnt / "etc/default/kiosk", kiosk_defaults(app))
    if rc != 0:
        return rc
    if app.units and _run_sudo(["systemctl", f"--root={mnt}", "enable", *app.units]) != 0:
        log.error(f"enabling {app.units} failed")
        return errno.EIO
    # The version marker on the boot partition is readable from any host
    # (mount the SD on a laptop to see what is on it); /opt/<app>/VERSION
    # is the same value inside the running system.
    marker = f"{app.name} {version}\n"
    rc = _write_sudo(mnt / "boot/firmware/KIOSK-VERSION.txt", marker)
    if rc != 0:
        return rc
    return _write_sudo(mnt / "opt" / app.name / "VERSION", marker)


def _stage_and_chroot(
    mnt: Path,
    rootfs_dir: Path,
    apps: list[App],
    pi_password: str,
    wifi_country: str,
) -> int:
    """Drop the overlays and apps into the mounted rootfs and run the
    chroot install."""

    # Bulk-copy the overlay trees. We preserve mode + timestamps but NOT
    # ownership; the tree spans both ext4 root and the mounted FAT32
    # /boot/firmware partition, and cp -a fails with rc=1 when trying
    # to preserve owner/group on FAT (it doesn't store Unix ownership).
    # Files land root-owned via sudo, which is what we want anyway;
    # /home/kiosk is chowned to its user inside the chroot.
    for tree in [rootfs_dir, *(a.rootfs for a in apps if a.rootfs)]:
        log.info(f"Copying overlay {tree}/. into chroot")
        if _run_sudo(["cp", "-r", "--preserve=mode,timestamps",
                      f"{tree}/.", str(mnt)]) != 0:
            return errno.EIO

    for app in apps:
        opt = mnt / "opt" / app.name
        if _run_sudo(["install", "-d", "-m", "0755", str(opt)]) != 0:
            return errno.EIO
        if _run_sudo(["install", "-m", "0755", str(app.script),
                      str(opt / f"{app.name}.py")]) != 0:
            return errno.EIO
        for src, dst in app.copy:
            log.info(f"Copying {src}/. into {dst}")
            target = mnt / dst.lstrip("/")
            if _run_sudo(["install", "-d", "-m", "0755", str(target)]) != 0:
                return errno.EIO
            if _run_sudo(["cp", "-r", "--preserve=mode,timestamps",
                          f"{src}/.", str(target)]) != 0:
                return errno.EIO

    # /boot/firmware/config.txt: append HDMI and audio tweaks with
    # begin/end markers (idempotent). The stock vc4-kms-v3d line is
    # commented out first, because the fragment loads the overlay with
    # noaudio and it should be loaded once.
    boot_fw = mnt / "boot" / "firmware"
    if _run_sudo(["sed", "-i", "s/^dtoverlay=vc4-kms-v3d$/#&/",
                  str(boot_fw / "config.txt")]) != 0:
        return errno.EIO
    rc = _append_with_markers(
        target=boot_fw / "config.txt",
        fragment_src=rootfs_dir / "boot" / "firmware" / "kiosk.txt",
        begin="# kiosk begin",
        end="# kiosk end",
    )
    if rc != 0:
        return rc
    # If the stock line ever changes form the sed misses it and the
    # overlay loads twice, once with HDMI audio. Fail the build instead.
    kms = subprocess.run(
        ["sudo", "grep", "-c", "^dtoverlay=vc4-kms-v3d", str(boot_fw / "config.txt")],
        capture_output=True, text=True,
    )
    if kms.stdout.strip() != "1":
        log.error(f"config.txt: expected one vc4-kms-v3d overlay, found {kms.stdout.strip()}")
        return errno.EIO

    # /boot/firmware/cmdline.txt: append quiet/plymouth flags.
    rc = _edit_cmdline(boot_fw / "cmdline.txt")
    if rc != 0:
        return rc

    # ssh marker is in the overlay tree (lands via cp -a); also ensure
    # it's there in case someone deleted it.
    _run_sudo(["touch", str(boot_fw / "ssh")])
    rc = _remove_cloud_init_seeds(boot_fw)
    if rc != 0:
        return rc

    # /etc/default/kiosk-wifi: country baked in for the wifi-unblock
    # service to read at every boot.
    rc = _write_sudo(mnt / "etc/default/kiosk-wifi",
                     f"COUNTRY={wifi_country}\n", mode="0644")
    if rc != 0:
        return rc

    # Generate the pi password hash on the host and hand it to the
    # chroot via /tmp/pi-creds. We deliberately do NOT use
    # /boot/firmware/userconf.txt, which userconfig.service reads. The
    # password is not logged: CI logs are public.
    log.info("preparing pi user")
    proc = subprocess.run(
        ["openssl", "passwd", "-6", pi_password],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        log.error(f"openssl passwd failed: {proc.stderr}")
        return errno.EIO
    pi_hash = proc.stdout.strip()
    rc = _write_sudo(mnt / "tmp/pi-creds",
                     f"pi:{pi_hash}\n", mode="0600")
    if rc != 0:
        return rc

    # A static qemu-aarch64 + binfmt lets execve arm64 binaries on amd64
    # transparently inside the chroot.
    qemu_static = _find_qemu_aarch64()
    if qemu_static is None:
        log.error(
            "static qemu-aarch64 not found. sudo apt install "
            "qemu-user-static binfmt-support (Ubuntu 26.04+: qemu-user-binfmt)."
        )
        return errno.ENOENT
    qemu_in_image = mnt / "usr/bin" / Path(qemu_static).name
    if _run_sudo(["cp", qemu_static, str(qemu_in_image)]) != 0:
        return errno.EIO

    # Save the image's resolv.conf, swap in the host's so apt can fetch.
    resolv = mnt / "etc/resolv.conf"
    resolv_bak = mnt / "etc/resolv.conf.kiosk-bak"
    saved_resolv = False
    if resolv.exists() or resolv.is_symlink():
        if _run_sudo(["mv", str(resolv), str(resolv_bak)]) != 0:
            return errno.EIO
        saved_resolv = True
    if _run_sudo(["cp", "/etc/resolv.conf", str(resolv)]) != 0:
        return errno.EIO

    # Bind-mount /proc /sys /dev /dev/pts; unmount the ones that were
    # mounted, also when a later one fails.
    bound: list[Path] = []
    try:
        for src in ("/proc", "/sys", "/dev", "/dev/pts"):
            dst = mnt / src.lstrip("/")
            if _run_sudo(["mkdir", "-p", str(dst)]) != 0:
                return errno.EIO
            if _run_sudo(["mount", "--bind", src, str(dst)]) != 0:
                return errno.EIO
            bound.append(dst)

        script_path = mnt / "tmp/kiosk-setup.sh"
        rc = _write_sudo(script_path, _render_install_script(apps), mode="0755")
        if rc != 0:
            return rc
        log.info("Running chroot kiosk install")
        rc = _run_sudo(["chroot", str(mnt), "/bin/bash", "/tmp/kiosk-setup.sh"])
        _run_sudo(["rm", "-f", str(script_path)])
        if rc != 0:
            return errno.EIO
    finally:
        for dst in reversed(bound):
            _run_sudo(["umount", str(dst)])

    # Restore resolv.conf, remove qemu-static.
    _run_sudo(["rm", "-f", str(resolv)])
    if saved_resolv:
        _run_sudo(["mv", str(resolv_bak), str(resolv)])
    _run_sudo(["rm", "-f", str(qemu_in_image)])

    # Zero unused space so the final gzip compresses well.
    log.info("Zeroing free space (helps gzip)")
    _run_shell(
        f"sudo dd if=/dev/zero of={mnt}/zero.fill bs=4M status=none || true"
    )
    _run_sudo(["rm", "-f", str(mnt / "zero.fill")])
    _run_shell("sync")
    return 0


def _render_install_script(apps: list[App]) -> str:
    """Bash that runs *inside* the arm64 chroot."""
    packages = list(APT_PACKAGES)
    for app in apps:
        packages += [p for p in app.packages if p not in packages]
    fstab = "\n".join(
        f"mkdir -p {line.split()[1]}\n"
        f"grep -qxF '{line}' /etc/fstab || echo '{line}' >> /etc/fstab"
        for line in [STATE_FSTAB, *(ln for app in apps for ln in app.fstab)])
    units = [u for app in apps for u in app.units]
    disable = f"systemctl disable {' '.join(units)}" if units else ":"
    return textwrap.dedent(f"""
        #!/bin/bash
        # kiosk customisation, runs inside the arm64 chroot transparently
        # via a static qemu-aarch64 + binfmt.
        set -euo pipefail
        export DEBIAN_FRONTEND=noninteractive
        export LC_ALL=C

        echo "[chroot] apt-get update"
        apt-get update

        echo "[chroot] installing X11, pygame, the apps' packages, network, plymouth"
        apt-get install -y --no-install-recommends {" ".join(packages)}

        echo "[chroot] plymouth: spinner theme"
        plymouth-set-default-theme spinner 2>/dev/null || true

        echo "[chroot] creating the kiosk autologin user"
        if ! id kiosk >/dev/null 2>&1; then
            useradd --create-home --shell /bin/bash kiosk
        fi
        for g in {KIOSK_GROUPS}; do
            if getent group "$g" >/dev/null; then
                usermod -aG "$g" kiosk
            fi
        done
        id kiosk   # fail-loud if useradd silently bailed

        # The overlay tree's /home/kiosk/.bash_profile was copied in as
        # root. Fix ownership now that the user exists.
        chown -R kiosk:kiosk /home/kiosk
        test -f /home/kiosk/.bash_profile

        echo "[chroot] creating pi user (ssh + sudo for debug)"
        if ! id pi >/dev/null 2>&1; then
            useradd --create-home --shell /bin/bash pi
        fi
        # Pi OS ships pi with a nologin shell and an sshd banner, both
        # meant to stay until userconfig.service runs; it is masked.
        usermod --shell /bin/bash pi
        rm -f /etc/ssh/sshd_config.d/rename_user.conf
        chpasswd -e < /tmp/pi-creds
        for g in sudo adm audio video render input plugdev dialout users; do
            if getent group "$g" >/dev/null; then
                usermod -aG "$g" pi
            fi
        done
        cat > /etc/sudoers.d/010-pi-nopasswd <<'CFG'
        pi ALL=(ALL) NOPASSWD: ALL
        CFG
        chmod 0440 /etc/sudoers.d/010-pi-nopasswd
        rm -f /tmp/pi-creds
        id pi

        # Debian defaults to allowed_users=console, which covers our tty1
        # case, but be explicit.
        mkdir -p /etc/X11
        cat > /etc/X11/Xwrapper.config <<'CFG'
        allowed_users=anybody
        needs_root_rights=yes
        CFG

        echo "[chroot] the state partition's and the apps' fstab entries"
        {{fstab}}

        echo "[chroot] mask userconfig.service (we created users ourselves)"
        systemctl mask userconfig.service
        test "$(readlink /etc/systemd/system/userconfig.service)" = /dev/null

        echo "[chroot] disable cloud-init"
        mkdir -p /etc/cloud
        touch /etc/cloud/cloud-init.disabled

        echo "[chroot] enabling getty@tty1, getty@tty2 rescue, sshd, "\
"NetworkManager, wifi-unblock, papirus, readonly"
        systemctl enable getty@tty1.service
        systemctl enable getty@tty2.service
        systemctl enable ssh.service
        systemctl enable NetworkManager.service
        systemctl enable kiosk-wifi-unblock.service
        systemctl enable kiosk-papirus.service
        systemctl enable kiosk-readonly.service

        # Installing overlayroot rebuilt every kernel's initramfs, with
        # MODULES=most from the rootfs tree; the Pi 4 boots initramfs8 and
        # the Pi 5 initramfs_2712.
        echo "[chroot] overlayroot is in every kernel's initramfs"
        lsinitramfs /boot/firmware/initramfs8 | grep overlayroot >/dev/null
        lsinitramfs /boot/firmware/initramfs_2712 | grep overlayroot >/dev/null

        # Packages may enable their units on install, as pcscd does with
        # pcscd.socket; each derived image enables only its app's.
        echo "[chroot] disabling the apps' units"
        {disable}

        # Sanity check: autologin drop-in must exist with our user.
        test -f /etc/systemd/system/getty@tty1.service.d/autologin.conf
        grep -q -- '--autologin kiosk' \\
             /etc/systemd/system/getty@tty1.service.d/autologin.conf

        systemctl daemon-reload 2>/dev/null || true

        echo "[chroot] slim: empty MOTD + remove kiosk-irrelevant packages"
        : > /etc/issue
        : > /etc/issue.net
        : > /etc/motd
        rm -f /etc/update-motd.d/*

        apt-get purge -y --auto-remove --allow-remove-essential \\
            triggerhappy dphys-swapfile 2>/dev/null || true
        apt-get purge -y man-db manpages info 2>/dev/null || true

        echo "[chroot] trim caches + docs + logs"
        apt-get clean
        rm -rf /var/lib/apt/lists/* \\
               /var/cache/apt/archives/*.deb \\
               /usr/share/man/* /usr/share/doc/* /usr/share/info/*
        find /var/log -type f -exec truncate -s 0 {{}} +
    """).lstrip().replace("{fstab}", fstab or ":")


# ---------------------------------------------------------------------
# Boot-partition helpers
# ---------------------------------------------------------------------
def _append_with_markers(
    target: Path, fragment_src: Path, begin: str, end: str
) -> int:
    """Append fragment_src to target wrapped in begin/end marker lines.
    Idempotent: if `begin` is already a line in target, no-op."""
    if not fragment_src.exists():
        log.error(f"missing fragment: {fragment_src}")
        return errno.ENOENT
    # grep -q via sudo (target is root-owned).
    rc = subprocess.call(
        ["sudo", "grep", "-q", "--", begin, str(target)],
    )
    if rc == 0:
        log.info(f"{target}: already has '{begin}' marker, skip append")
        return 0
    fragment = fragment_src.read_text()
    appendage = f"\n{begin}\n{fragment.rstrip()}\n{end}\n"
    return _append_sudo(target, appendage)


def _remove_cloud_init_seeds(boot_fw: Path) -> int:
    """Delete ``CLOUD_INIT_SEEDS`` from the mounted boot partition."""
    for name in CLOUD_INIT_SEEDS:
        if _run_sudo(["rm", "-f", str(boot_fw / name)]) != 0:
            return errno.EIO
    return 0


def _edit_cmdline(cmdline_path: Path) -> int:
    """Apply CMDLINE_SED to /boot/firmware/cmdline.txt, idempotent via
    the ``kiosk-quiet`` sentinel."""
    rc = subprocess.call(
        ["sudo", "grep", "-q", "kiosk-quiet", str(cmdline_path)],
    )
    if rc == 0:
        return 0
    return _run_sudo(["sed", "-i", "-E", *CMDLINE_SED, str(cmdline_path)])


# ---------------------------------------------------------------------
# Subprocess helpers
# ---------------------------------------------------------------------
def _run(cmd: list[str], stdout_path: Path | None = None) -> int:
    log.debug(" ".join(cmd))
    if stdout_path is not None:
        with stdout_path.open("wb") as fh:
            return subprocess.call(cmd, stdout=fh)
    return subprocess.call(cmd)


def _run_shell(cmdline: str) -> int:
    """Run via the shell so redirections (``>``, ``|``) work; used for
    the gzip-to-stdout-redirected-to-file pattern."""
    log.debug(f"sh -c '{cmdline}'")
    return subprocess.call(["sh", "-c", cmdline])


def _find_qemu_aarch64() -> str | None:
    """Path of a static qemu-aarch64 on the build host, or None.

    Debian and Ubuntu up to 24.04 ship it as qemu-aarch64-static. From
    Ubuntu 26.04 qemu-user is static itself and the binary is plain
    qemu-aarch64, so that name is accepted only when it is a static
    build: a dynamic one cannot run inside the arm64 chroot."""
    path = shutil.which("qemu-aarch64-static")
    if path:
        return path
    path = shutil.which("qemu-aarch64")
    if path and _is_static_elf(Path(path)):
        return path
    return None


def _is_static_elf(path: Path) -> bool:
    """True when the ELF at `path` has no PT_INTERP program header,
    i.e. it needs no dynamic loader."""
    try:
        data = path.read_bytes()
    except OSError:
        return False
    if data[:4] != b"\x7fELF" or data[4] != 2 or data[5] != 1:
        return False  # only 64-bit little-endian hosts are supported
    phoff = int.from_bytes(data[0x20:0x28], "little")
    phentsize = int.from_bytes(data[0x36:0x38], "little")
    phnum = int.from_bytes(data[0x38:0x3A], "little")
    pt_interp = 3
    for i in range(phnum):
        off = phoff + i * phentsize
        if int.from_bytes(data[off:off + 4], "little") == pt_interp:
            return False
    return True


def _run_sudo(cmd: list[str]) -> int:
    log.debug("sudo " + " ".join(str(c) for c in cmd))
    return subprocess.call(["sudo", *cmd])


_VERSION_RE = re.compile(r'^__version__\s*=\s*"([^"]+)"', re.MULTILINE)


def _extract_app_version(app_path: Path) -> str:
    """Return the ``__version__`` string from an app without importing
    it (the script runs on the build host, which has no pygame), or
    ``"unknown"``."""
    try:
        m = _VERSION_RE.search(app_path.read_text(encoding="utf-8"))
    except OSError:
        return "unknown"
    return m.group(1) if m else "unknown"


def _write_sudo(path: Path, content: str, mode: str = "0644") -> int:
    """Write `content` to a root-owned `path` via ``sudo tee``, then chmod."""
    log.debug(f"write {path} ({len(content)} bytes)")
    with subprocess.Popen(
        ["sudo", "tee", str(path)],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
    ) as proc:
        proc.communicate(content.encode())
        if proc.returncode != 0:
            return errno.EIO
    return _run_sudo(["chmod", mode, str(path)])


def _append_sudo(path: Path, content: str) -> int:
    log.debug(f"append {len(content)} bytes to {path}")
    with subprocess.Popen(
        ["sudo", "tee", "-a", str(path)],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
    ) as proc:
        proc.communicate(content.encode())
        return 0 if proc.returncode == 0 else errno.EIO


def _losetup_attach(raw_path: Path) -> tuple[int, str]:
    """Attach raw_path to a loop device with --partscan; return /dev/loopN."""
    proc = subprocess.run(
        ["sudo", "losetup", "--find", "--show", "--partscan", str(raw_path)],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        log.error(f"losetup attach failed: {proc.stderr.strip()}")
        return errno.EIO, ""
    loop = proc.stdout.strip()
    if not loop.startswith("/dev/"):
        log.error(f"losetup unexpected output: {proc.stdout!r}")
        return errno.EIO, ""
    log.info(f"losetup -> {loop}")
    return 0, loop


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()
