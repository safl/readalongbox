# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: BSD-3-Clause

"""Build, serve and clean the documentation of toyboxes"""

import shutil
import subprocess
import sys
from pathlib import Path


def find_docs_root():
    """Return the first directory, from the cwd upward, that holds src/conf.py
    or docs/src/conf.py"""

    cur = Path.cwd()
    while True:
        if (cur / "src" / "conf.py").exists():
            return cur
        if (cur / "docs" / "src" / "conf.py").exists():
            return cur / "docs"
        parent = cur.parent
        if parent == cur:
            break
        cur = parent

    raise SystemExit("Unable to find docs root (no src/conf.py found)")


def build_html():
    """Build the HTML documentation with Sphinx, failing on any warning, so a
    broken reference fails the build in CI"""

    docs_root = find_docs_root()
    cmd = [
        sys.executable,
        "-m",
        "sphinx",
        "-E",
        "-W",
        "--keep-going",
        "-b",
        "html",
        str(docs_root / "src"),
        str(docs_root / "builddir" / "html"),
    ]
    raise SystemExit(subprocess.call(cmd))


def serve():
    """Serve the HTML documentation with sphinx-autobuild, which rebuilds it
    when a source file changes"""

    docs_root = find_docs_root()
    cmd = [
        sys.executable,
        "-m",
        "sphinx_autobuild",
        str(docs_root / "src"),
        str(docs_root / "builddir" / "html"),
    ] + sys.argv[1:]
    raise SystemExit(subprocess.call(cmd))


def clean():
    """Remove the build directory of the documentation"""

    docs_root = find_docs_root()
    builddir = docs_root / "builddir"

    if builddir.exists():
        shutil.rmtree(builddir)
        print(f"Removed {builddir}")
    else:
        print(f"Nothing to clean ({builddir} does not exist)")
