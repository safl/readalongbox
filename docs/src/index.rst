.. SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
..
.. SPDX-License-Identifier: BSD-3-Clause

toyboxes
========

.. image:: https://github.com/safl/toyboxes/actions/workflows/ci.yml/badge.svg?branch=main
   :target: https://github.com/safl/toyboxes/actions/workflows/ci.yml
   :alt: ci

.. image:: https://github.com/safl/toyboxes/actions/workflows/image.yml/badge.svg?branch=main
   :target: https://github.com/safl/toyboxes/actions/workflows/image.yml
   :alt: image

.. image:: https://github.com/safl/toyboxes/actions/workflows/docs.yml/badge.svg?branch=main
   :target: https://github.com/safl/toyboxes/actions/workflows/docs.yml
   :alt: docs

**toyboxes** is two apps for a Raspberry Pi 4, each with a Raspberry Pi OS
Trixie image that boots straight into it:

**readalongbox**
  A player for read-along books that came with a cassette tape, and for
  whole tapes as audiobooks. Placing a book or a card with an RFID tag on the
  reader plays its tape. See :ref:`sec-readalongbox`.

**smashbox**
  A fullscreen keyboard smash toy for toddlers, with counting, alphabet and
  whack-a-mole games. See :ref:`sec-smashbox`.

One build installs both apps and the shared kiosk setup into a base image,
then derives ``readalongbox-rpi-arm64.img.gz`` and
``smashbox-rpi-arm64.img.gz`` from it. An image starts only its own app; to
change apps, flash the other image. Both images log the user ``kiosk`` in
on tty1, play sound through the 3.5 mm jack, and mount their root filesystem
read-only, so that pulling the plug cannot damage it. Both support the
PaPiRus e-ink HAT and have a rescue user ``pi`` on tty2 and SSH. See
:ref:`sec-images`.

The project is hosted on `GitHub <https://github.com/safl/toyboxes>`_, and
its documentation is at `safl.dk/toyboxes <https://safl.dk/toyboxes>`_.

.. toctree::
   :caption: The apps
   :hidden:

   readalongbox/index.rst
   books/index.rst
   smashbox/index.rst

.. toctree::
   :caption: The images
   :hidden:

   images/index.rst

.. toctree::
   :caption: Project
   :hidden:

   desktop/index.rst
   codebase/index.rst
