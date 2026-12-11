.. SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
..
.. SPDX-License-Identifier: BSD-3-Clause

.. _sec-desktop:

On a desktop
============

Both apps run in a window on a Linux desktop:

.. code-block:: console

   $ make venv PY=python3.13
   $ make run-smashbox
   $ make demo
   $ make run-readalongbox

``make demo`` writes a synthetic book to ``books/demo``, through the same
import tool as a real book. pygame 2.6 has no wheel for Python 3.14;
``uv python find 3.13`` gives a path for ``PY`` if no 3.13 is installed
system-wide. ``pyscard`` is optional and needs ``libpcsclite-dev`` to build;
without it readalongbox runs without RFID.
