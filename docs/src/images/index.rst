.. SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
..
.. SPDX-License-Identifier: BSD-3-Clause

.. _sec-images:

The images
==========

Each app has a Raspberry Pi OS Trixie Lite image for the Raspberry Pi 4
that boots straight into it: ``getty`` logs the user ``kiosk`` in on tty1,
and its profile starts the app, under X when a monitor is connected. When
the app exits, it starts again. The user ``pi`` is the rescue user, on tty2
(Ctrl+Alt+F2) and over SSH, with the password set in ``configs/rpi.toml``.

Getting an image
----------------

Pushing a ``v*`` tag publishes both images in a GitHub Release, see
`the releases <https://github.com/safl/toyboxes/releases>`_. GitHub also
builds the images on every push that changes what goes into them, and
keeps them for 7 days as the ``kiosk-rpi-arm64`` artifact of the ``image``
workflow run. To fetch the newest:

.. code-block:: console

   $ gh run download --repo safl/toyboxes --name kiosk-rpi-arm64

Flash an image with Raspberry Pi Imager ("Use custom"), with
`bty <https://safl.dk/bty>`_, or with ``dd``:

.. code-block:: console

   $ gzip -dc readalongbox-rpi-arm64.img.gz | sudo dd of=/dev/sdX bs=4M conv=fsync status=progress

Building the images
-------------------

The build runs on Linux and needs ``qemu-user-static binfmt-support sudo
parted losetup gzip xz-utils curl openssl e2fsprogs``, plus cijoe. On Ubuntu
26.04 and later, install ``qemu-user-binfmt`` instead of
``qemu-user-static``:

.. code-block:: console

   $ make media-deps
   $ make image

The images land in ``~/system_imaging/disk/<app>-rpi-arm64.img.gz``. Change
the rescue user's password in ``configs/rpi.toml`` before building an image
you hand to anyone. An app is added by a ``[kiosk.apps.<name>]`` table in
``configs/rpi.toml`` and a directory under ``apps/``.

.. _sec-images-readonly:

The read-only root
------------------

Both boxes are powered off by pulling the plug, and a power loss during a
write can damage the SD card's root filesystem so that the Pi no longer
boots. From the second boot on, the root filesystem is therefore mounted
read-only, under a layer in RAM that takes the writes, and
``/boot/firmware`` is mounted read-only as well. The first boot runs with
the root writable, so that the SSH host keys and the machine id are written
to the SD card, and then reboots once by itself.

What must survive a reboot, readalongbox's bookmarks, goes on a 64 MiB
partition after the root partition, labelled ``KIOSKSTATE`` and mounted at
``/var/lib/kiosk``. Everything else written while the box runs is gone
after a reboot, the app's log and wifi set up with ``nmtui`` included.

To change files on the SD card for good while the root is read-only, run
``sudo overlayroot-chroot`` and make the change in the shell it opens, which
sees the SD card's root writable. To make the root writable from the next
boot, run ``sudo kiosk-readonly disable`` and reboot; ``sudo kiosk-readonly
enable`` and a reboot turn it back on.

To check it on a running box, log in as ``pi``:

.. code-block:: console

   $ findmnt /
   $ findmnt /var/lib/kiosk

The first shows an ``overlay`` filesystem, and the second the
``KIOSKSTATE`` partition, read-write.
