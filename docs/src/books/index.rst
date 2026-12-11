.. SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
..
.. SPDX-License-Identifier: BSD-3-Clause

.. _sec-books:

Books
=====

A book is a directory with a ``book.toml``, a recording, and optionally a
cover and page scans. ``apps/readalongbox/tools/readalongbox_import.py``
makes one from a digitized tape: a read-along book from a side with
page-turn chimes, or an audiobook from a whole tape. Both are encoded to
mono Ogg Vorbis at the same loudness, -18 LUFS, so every book plays at the
same volume, and the stretches where the cassette player was stopped are
cut out. The tool needs ffmpeg.

Read-along books
----------------

Record the side of the tape that has the page-turn chimes to a WAV file,
for example with Audacity and the cassette deck on a line input. Cut one
chime out of the recording as the reference, check what it finds, then
write the book to the stick:

.. code-block:: console

   $ .venv/bin/python apps/readalongbox/tools/readalongbox_import.py chime side-a.wav 41.2 42.4 chime.wav
   $ .venv/bin/python apps/readalongbox/tools/readalongbox_import.py turns side-a.wav chime.wav
   $ .venv/bin/python apps/readalongbox/tools/readalongbox_import.py book --title "The Title" \
       --audio side-a.wav --chime chime.wav --tag 04A1B2C3D4E5F6 \
       --out /path/to/READALONG/books/the-title

``--pages DIR`` adds page scans, which must number one more than the turns
found; ``--cover`` adds a cover image. When the narration matches the
reference nearly as well as the chimes do, raise ``--threshold`` from its
default of 0.5, or cut a longer reference.

Audiobooks
----------

A tape without page-turn chimes becomes an audiobook: one recording of its
sides, joined in order, with chapters that previous and next move between.
The chapters come from the pauses between songs (``--pauses``), from a
jingle that starts each chapter (``--chime``), or by hand (``--chapters``,
seconds):

.. code-block:: console

   $ .venv/bin/python apps/readalongbox/tools/readalongbox_import.py audiobook \
       --title "The Title" --audio side-a.wav --audio side-b.wav --pauses \
       --cover cover.jpg --tag E60A5303 --out /path/to/READALONG/books/the-title

The box remembers where each audiobook was left, and opens it there; one
played to the end starts from the top. The bookmarks are kept on the
image's state partition, see :ref:`sec-images-readonly`.

Tags
----

A book plays when one of its ``tags`` is placed on the reader. A tag is a
sticker inside the book, or a card for a tape without a book. Any tag that
the reader can read works, such as NTAG stickers and MIFARE Classic cards.
The UID of a tag is shown in the supervisor panel when the tag is placed on
the box's reader, or printed by ``readalongbox_import.py tag`` on a Linux
host with pcscd and pyscard. A tag is given to a book with ``--tag``, or by
adding it to ``book.toml``.

``book.toml``
-------------

.. code-block:: toml

   title = "The Title"
   audio = "audio.ogg"
   turns = [14.2, 41.0, 63.5]
   cover = "cover.jpg"
   pages = ["page-00.jpg", "page-01.jpg", "page-02.jpg", "page-03.jpg"]
   tags = ["04A1B2C3D4E5F6"]

Only ``audio`` is required. An audiobook has ``chapters`` in place of
``turns``, and ``duration``, which the screen uses for its progress bar.

The stick
---------

Format the stick FAT32 or exFAT, label it ``READALONG``, and put the book
directories under ``books/``. The label is not ``READALONGBOX`` because FAT32
and exFAT labels hold at most 11 characters.
