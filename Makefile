# Gadgetry: run, check and package. Details in packaging/README.md and packaging/BUILDING.md.
# Every target is free (no paid accounts) and none downloads anything except `flatpak`.

APP_ID  := com.amolven.gadgetry
VERSION := $(shell sed -n 's/^__version__ *= *"\(.*\)".*/\1/p' gadgetry/__init__.py)
OUT     ?= packaging/dist

.PHONY: help run test deb deb-inspect check icons flatpak pyinstaller clean

help:
	@echo "make run          run the desktop app from source"
	@echo "make test         run the test suite (no devices or network needed)"
	@echo "make deb          build $(OUT)/gadgetry_$(VERSION)_all.deb with dpkg-deb"
	@echo "make deb-inspect  show control fields and file list of that .deb"
	@echo "make check        validate desktop file + AppStream metadata, compare versions"
	@echo "make icons        regenerate packaging/icons/*.ico and -256.png from the SVG"
	@echo "make flatpak      build + install the Flatpak for this user (needs flatpak-builder, downloads sources)"
	@echo "make pyinstaller  onedir build (Windows MSYS2 / macOS Homebrew; see packaging/BUILDING.md)"

run:
	python3 -m gadgetry gui

test:
	cd tests && nice -n 19 python3 -m unittest discover -p 'test_*.py'

deb:
	nice -n 10 sh packaging/build-deb.sh $(OUT)

deb-inspect:
	dpkg-deb -I $(OUT)/gadgetry_$(VERSION)_all.deb
	dpkg-deb -c $(OUT)/gadgetry_$(VERSION)_all.deb

check:
	desktop-file-validate packaging/$(APP_ID).desktop
	-appstreamcli validate --no-net packaging/$(APP_ID).metainfo.xml
	@grep -q '<release version="$(VERSION)"' packaging/$(APP_ID).metainfo.xml \
		&& echo "metainfo release matches __version__ $(VERSION)" \
		|| { echo "metainfo.xml has no <release version=\"$(VERSION)\">"; exit 1; }

icons:
	python3 -B packaging/icons/make-icons.py

flatpak:
	cd packaging/flatpak && flatpak-builder --user --install --force-clean build-dir $(APP_ID).yml

pyinstaller:
	pyinstaller --noconfirm --clean packaging/pyinstaller/gadgetry.spec

clean:
	rm -rf $(OUT) build dist *.egg-info packaging/windows/Output packaging/flatpak/build-dir packaging/flatpak/.flatpak-builder
