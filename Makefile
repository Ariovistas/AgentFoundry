# Common tasks. Everything runs offline with the scripted model.
PY ?= python3
HOME_DIR ?= .agentfoundry

.PHONY: install lint test demo seed serve screenshots docker compose clean

install:            ## editable install with test and lint tools
	$(PY) -m pip install -e '.[dev]'

lint:               ## ruff + a syntax check of the web UI script
	ruff check .
	node --check agentfoundry/static/app.js

test:               ## the full test suite
	pytest -q

demo:               ## the 17-part offline feature tour
	agentfoundry demo

seed:               ## fill $(HOME_DIR) with the synthetic demo workspace
	agentfoundry --home $(HOME_DIR) seed

serve: seed         ## web workbench on http://127.0.0.1:8765
	agentfoundry --home $(HOME_DIR) serve

screenshots:        ## regenerate docs/screenshots (needs PyQt6-WebEngine and xvfb-run)
	xvfb-run -a $(PY) scripts/screenshots.py

docker:             ## build the image
	docker build -t agentfoundry:local .

compose:            ## run with docker compose (copy .env.example to .env first)
	docker compose up --build

clean:
	rm -rf demo-output demo-output-backup demo-output-restored .pytest_cache .ruff_cache build *.egg-info
