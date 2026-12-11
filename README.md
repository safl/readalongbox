<!--
SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>

SPDX-License-Identifier: BSD-3-Clause
-->

# toyboxes

*Raspberry Pi kiosk toys for small children, each in a box.*

[![ci](https://github.com/safl/toyboxes/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/safl/toyboxes/actions/workflows/ci.yml)
[![image](https://github.com/safl/toyboxes/actions/workflows/image.yml/badge.svg?branch=main)](https://github.com/safl/toyboxes/actions/workflows/image.yml)
[![Documentation](https://img.shields.io/badge/docs-safl.dk%2Ftoyboxes-blue)](https://safl.dk/toyboxes)

Two apps for a Raspberry Pi 4, each with a Raspberry Pi OS Trixie image that
boots straight into it: **readalongbox**, a player for read-along books and
audiobooks from cassette tapes, started by placing a book or a card on an
RFID reader, and **smashbox**, a keyboard smash toy for toddlers. Both images
mount their root filesystem read-only, so the boxes are switched off by
pulling the plug. The images are published with each
[release](https://github.com/safl/toyboxes/releases).

## Documentation

The apps, making books from tapes, building and flashing the images, and the
read-only root are described at:

### -> <https://safl.dk/toyboxes>

## License

The code is BSD-3-Clause, see `LICENSE`. The recorded sounds under
`apps/smashbox/assets/sounds/` carry their own licenses, listed in
`apps/smashbox/assets/sounds/ATTRIBUTIONS.md`.
