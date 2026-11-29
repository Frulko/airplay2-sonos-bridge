.PHONY: help test dist release release-dry release-undo

help:
	@echo "make test                  the tests"
	@echo "make dist                  the file for this machine, in dist/"
	@echo "make release               checks, next version, tag, push, watch the workflow"
	@echo "make release BUMP=minor    patch | minor | major | X.Y.Z (YES=1: no question)"
	@echo "make release-dry           shows the version and the commits, tags nothing"
	@echo "make release-undo TAG=v0.1.2   removes a tag and its release"

test:
	@python3 -m unittest discover tests

dist:
	@tools/dist
	@tools/smoke dist/airplay2-sonos-bridge-$$(uname -s | sed 's/Darwin/macos/;s/Linux/linux/')-$$(uname -m)

release:
	@tools/release $(if $(BUMP),--bump $(BUMP)) $(if $(YES),--yes) $(if $(NO_WATCH),--no-watch)

release-dry:
	@tools/release --dry-run $(if $(BUMP),--bump $(BUMP))

release-undo:
	@tools/release --undo $(TAG)
