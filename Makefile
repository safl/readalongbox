# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: BSD-3-Clause

VENV     ?= .venv
PY       ?= python3
PYTHON   ?= $(VENV)/bin/python
PIP      ?= $(VENV)/bin/pip
VARIANT  ?= rpi
IMAGE_DIR ?= $(HOME)/system_imaging/disk
APPS      := smashbox readalongbox
SMASHBOX  := apps/smashbox/smashbox.py
READALONG := apps/readalongbox/readalongbox.py
TOOLS     := apps/readalongbox/tools
# Every app's __version__ states the repository's one version; a test
# checks that they agree.
VERSION   := $(shell awk -F'"' '/^__version__/ {print $$2; exit}' $(SMASHBOX) 2>/dev/null)

.DEFAULT_GOAL := help

.PHONY: help venv run-smashbox run-readalongbox demo lint test media-deps image \
        docs-build-prep docs-build docs-view docs clean clean-image distclean

help:
	@echo "Kiosk apps v$(VERSION) for a Raspberry Pi: $(APPS)"
	@echo
	@echo "Dev:"
	@echo "  make venv               Create $(VENV) with pygame, numpy, gpiozero, pillow,"
	@echo "                          streamdeck, pyscard (if it builds), ruff, pytest"
	@echo "  make run-smashbox       Run smashbox, windowed"
	@echo "  make demo               Build a synthetic book into books/demo"
	@echo "  make run-readalongbox   Run readalongbox, windowed, on books/"
	@echo "  make lint               Run ruff over the Python sources"
	@echo "  make test               Run the test suite (headless)"
	@echo
	@echo "Images (cijoe-driven; needs passwordless sudo + qemu-user-static):"
	@echo "  make media-deps         pipx install cijoe (one-time)"
	@echo "  make image              Bake once, derive one flashable image per app"
	@echo "                            -> $(IMAGE_DIR)/<app>-$(VARIANT)-arm64.img.gz"
	@echo
	@echo "Docs:"
	@echo "  make docs-build-prep    pipx install the docs tooling (one-time)"
	@echo "  make docs-build         Build the HTML documentation -> docs/builddir/html"
	@echo "  make docs-view          Serve the documentation, rebuilt on every change"
	@echo "  make docs               Both docs-build-prep and docs-build"
	@echo
	@echo "Cleanup:"
	@echo "  make clean              Remove venv"
	@echo "  make clean-image        Remove built image artefacts + cijoe output"
	@echo "  make distclean          Both of the above"

# streamdeck is pinned to the version Pi OS Trixie packages. pyscard
# builds from source where it has no wheel and needs libpcsclite-dev for
# that; the apps and tests run without it.
$(VENV):
	$(PY) -m venv $(VENV)
	$(PIP) install --upgrade pip
	$(PIP) install pygame numpy gpiozero pillow streamdeck==0.9.1 ruff pytest
	-$(PIP) install pyscard

venv: $(VENV)

run-smashbox: venv
	SMASHBOX_WINDOWED=1 $(PYTHON) $(SMASHBOX)

run-readalongbox: venv
	READALONGBOX_WINDOWED=1 $(PYTHON) $(READALONG)

demo: venv
	rm -rf books/demo .demo-raw
	$(PYTHON) $(TOOLS)/make_demo_book.py .demo-raw
	$(PYTHON) $(TOOLS)/readalongbox_import.py chime .demo-raw/side-a.wav 6.0 6.9 .demo-raw/chime.wav
	$(PYTHON) $(TOOLS)/readalongbox_import.py book --title "Demo" --audio .demo-raw/side-a.wav \
	    --chime .demo-raw/chime.wav --pages .demo-raw/scans --out books/demo
	rm -rf .demo-raw

lint: venv
	$(VENV)/bin/ruff check apps scripts tests

test: venv
	SDL_VIDEODRIVER=dummy SDL_AUDIODRIVER=dummy $(PYTHON) -m pytest

# ---------- Image build (cijoe) -----------------------------------------

media-deps:
	pipx install cijoe
	pipx ensurepath

image:
	cijoe tasks/build.yaml --monitor -c configs/$(VARIANT).toml
	@echo
	@echo "=================================================================="
	@echo " Images ready to flash, v$(VERSION)"
	@echo "=================================================================="
	@for app in $(APPS); do \
	    gz="$(IMAGE_DIR)/$$app-$(VARIANT)-arm64.img.gz"; \
	    if [ -f "$$gz" ]; then \
	        echo "  $$gz  ($$(du -h "$$gz" | cut -f1))"; \
	    else \
	        echo "  $$gz missing; check cijoe-output/ for errors"; \
	    fi; \
	done
	@echo
	@echo "Flash with whichever tool you prefer:"
	@echo "  rpi-imager           (point it at the .img.gz file)"
	@echo "  bty flash file://$(IMAGE_DIR)/<app>-$(VARIANT)-arm64.img.gz /dev/sdX --yes"
	@echo "  gzip -dc <app>-$(VARIANT)-arm64.img.gz | sudo dd of=/dev/sdX bs=4M conv=fsync status=progress"
	@echo "=================================================================="

# ---------- Documentation ------------------------------------------------

docs-build-prep:
	pipx install docs/tooling --force

docs-build:
	toyboxes-docs-clean
	toyboxes-docs-build-html

docs-view:
	toyboxes-docs-serve --open-browser

docs: docs-build-prep docs-build

clean:
	rm -rf $(VENV) .pytest_cache .ruff_cache
	find . -name __pycache__ -type d -prune -exec rm -rf {} +

clean-image:
	rm -rf cijoe-output cijoe-archive
	rm -f $(IMAGE_DIR)/kiosk-$(VARIANT)-arm64.img
	for app in $(APPS); do \
	    rm -f $(IMAGE_DIR)/$$app-$(VARIANT)-arm64.img $(IMAGE_DIR)/$$app-$(VARIANT)-arm64.img.gz \
	          $(IMAGE_DIR)/$$app-$(VARIANT)-arm64.img.gz.sha256; \
	done

distclean: clean clean-image
