# SPDX-FileCopyrightText: Simon A. F. Lund <os@safl.dk>
#
# SPDX-License-Identifier: BSD-3-Clause

VENV     ?= .venv
PY       ?= python3
PYTHON   ?= $(VENV)/bin/python
PIP      ?= $(VENV)/bin/pip
APP      ?= readalongbox.py
VARIANT  ?= rpi
IMAGE_DIR ?= $(HOME)/system_imaging/disk
IMAGE     := readalongbox-$(VARIANT)-arm64
# __version__ in readalongbox.py is the one source of the version.
VERSION   := $(shell awk -F'"' '/^__version__/ {print $$2; exit}' $(APP) 2>/dev/null)

.DEFAULT_GOAL := help

.PHONY: help venv run run-fullscreen demo lint test media-deps image clean clean-image distclean

help:
	@echo "Readalongbox v$(VERSION): read-along books from tape, on a Raspberry Pi"
	@echo
	@echo "Dev:"
	@echo "  make venv             Create $(VENV) with pygame, numpy, gpiozero, streamdeck, pyscard, ruff, pytest"
	@echo "  make demo             Build a synthetic book into books/demo"
	@echo "  make run              Run the app locally, windowed, on books/"
	@echo "  make run-fullscreen   Same, but fullscreen"
	@echo "  make lint             Run ruff over the Python sources"
	@echo "  make test             Run the test suite (headless)"
	@echo
	@echo "Image (cijoe-driven; needs passwordless sudo + qemu-user-static):"
	@echo "  make media-deps       pipx install cijoe (one-time)"
	@echo "  make image            Build a flashable Raspberry Pi OS image"
	@echo "                          -> $(IMAGE_DIR)/$(IMAGE).img.gz"
	@echo
	@echo "Cleanup:"
	@echo "  make clean            Remove venv"
	@echo "  make clean-image      Remove built image artefacts + cijoe output"
	@echo "  make distclean        Both of the above"

# streamdeck is pinned to the version Pi OS Trixie packages. pyscard
# builds from source where it has no wheel and needs libpcsclite-dev for
# that; the app and tests run without it.
$(VENV):
	$(PY) -m venv $(VENV)
	$(PIP) install --upgrade pip
	$(PIP) install pygame numpy gpiozero pillow streamdeck==0.9.1 ruff pytest
	-$(PIP) install pyscard

venv: $(VENV)

run: venv
	READALONGBOX_WINDOWED=1 $(PYTHON) $(APP)

run-fullscreen: venv
	$(PYTHON) $(APP)

demo: venv
	rm -rf books/demo .demo-raw
	$(PYTHON) tools/make_demo_book.py .demo-raw
	$(PYTHON) tools/readalongbox_import.py chime .demo-raw/side-a.wav 6.0 6.9 .demo-raw/chime.wav
	$(PYTHON) tools/readalongbox_import.py book --title "Demo" --audio .demo-raw/side-a.wav \
	    --chime .demo-raw/chime.wav --pages .demo-raw/scans --out books/demo
	rm -rf .demo-raw

lint: venv
	$(VENV)/bin/ruff check $(APP) scripts tests tools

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
	@echo " Image ready to flash, readalongbox v$(VERSION)"
	@echo "=================================================================="
	@if [ -f "$(IMAGE_DIR)/$(IMAGE).img.gz" ]; then \
	    echo "  $(IMAGE_DIR)/$(IMAGE).img.gz"; \
	    echo "  $(IMAGE_DIR)/$(IMAGE).img.gz.sha256"; \
	    echo "  $(IMAGE_DIR)/$(IMAGE).img"; \
	    echo; \
	    sz=$$(du -h "$(IMAGE_DIR)/$(IMAGE).img.gz" | cut -f1); \
	    echo "  compressed size: $$sz"; \
	    echo; \
	    echo "Flash with whichever tool you prefer:"; \
	    echo "  rpi-imager           (point it at the .img.gz file)"; \
	    echo "  bty flash file://$(IMAGE_DIR)/$(IMAGE).img.gz /dev/sdX --yes"; \
	    echo "  sudo dd if=$(IMAGE_DIR)/$(IMAGE).img of=/dev/sdX bs=4M conv=fsync status=progress"; \
	else \
	    echo "  (image not found; check cijoe-output/ for errors)"; \
	fi
	@echo "=================================================================="

clean:
	rm -rf $(VENV) .pytest_cache .ruff_cache
	find . -name __pycache__ -type d -prune -exec rm -rf {} +

clean-image:
	rm -rf cijoe-output cijoe-archive
	rm -f $(IMAGE_DIR)/$(IMAGE).img \
	      $(IMAGE_DIR)/$(IMAGE).img.gz \
	      $(IMAGE_DIR)/$(IMAGE).img.gz.sha256

distclean: clean clean-image
