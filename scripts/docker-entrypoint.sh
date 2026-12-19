#!/bin/sh
# Container entrypoint: migrate, optionally seed the synthetic demo, then serve.
# With arguments, runs the CLI instead (e.g. `docker compose run --rm agentfoundry demo`).
set -eu
if [ "$#" -gt 0 ]; then
  exec agentfoundry "$@"
fi
agentfoundry migrate
if [ "${AF_SEED_DEMO:-0}" = "1" ]; then
  agentfoundry seed
fi
exec agentfoundry serve --host "${AF_HOST:-0.0.0.0}" --port "${AF_PORT:-8765}"
