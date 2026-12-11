# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: BSD-3-Clause

import re
from pathlib import Path

# The apps are scripts, not an installed package; both carry the
# repository's one version.
_APP = Path(__file__).parents[2] / "apps" / "readalongbox" / "readalongbox.py"

project = "toyboxes"
copyright = "2026, Simon A. F. Lund"
author = "Simon A. F. Lund"
release = re.search(r'^__version__ = "([^"]+)"', _APP.read_text(), re.M).group(1)

extensions = [
    "sphinx.ext.githubpages",
    "sphinx_copybutton",
]

# The copy button of a console block copies its commands without the prompt
# and without their output, ready to paste into a shell
copybutton_prompt_text = "$ "

templates_path = ["_templates"]
exclude_patterns = ["builddir", "Thumbs.db", ".DS_Store"]

html_theme = "furo"
html_title = f"toyboxes {release}"
html_static_path = ["_static"]
# Keep straight quotes and "--" as written; smartquotes would turn them into
# curly quotes and dashes, which the writing style leaves out
smartquotes = False
