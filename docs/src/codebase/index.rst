.. SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
..
.. SPDX-License-Identifier: BSD-3-Clause

.. _sec-codebase:

Codebase
========

``apps/readalongbox/``
  readalongbox, its import tools, and ``rootfs/``, the files only its image
  needs.

``apps/smashbox/``
  smashbox, its recorded sounds, and its ``rootfs/``.

``rootfs/``
  The kiosk setup that both images share: the autologin, the profile that
  starts the app, the read-only root, the PaPiRus loader.

``tasks/``, ``configs/``, ``scripts/``
  The cijoe workflow that builds the images.

``tests/``
  The tests of both apps, of the import tool, and of the build script and
  both ``rootfs`` trees.

``docs/``
  This documentation.

``CLAUDE.md`` describes the structure and the boot sequence in more detail.

Lint and test
-------------

.. code-block:: console

   $ make lint
   $ make test

CI runs both on every push to main and on pull requests.

Documentation
-------------

The documentation is built with Sphinx from ``docs/src``, and published to
`safl.dk/toyboxes <https://safl.dk/toyboxes>`_ on every push to main. To
build it and view it locally:

.. code-block:: console

   $ make docs
   $ make docs-view

``make docs`` installs the tooling in ``docs/tooling`` with pipx and builds
the HTML into ``docs/builddir/html``; a warning fails the build.

Releases
--------

Both apps carry the repository's one version in ``__version__``. Pushing a
``v*`` tag builds both images, stamps the tag into both apps, and publishes
the images in one GitHub Release.

License
-------

The code is BSD-3-Clause, see ``LICENSE``. The recorded sounds under
``apps/smashbox/assets/sounds/`` carry their own licenses: public domain,
CC0, CC-BY and CC-BY-SA. ``apps/smashbox/assets/sounds/ATTRIBUTIONS.md``
lists each one, with the credit lines the CC-BY ones require.
