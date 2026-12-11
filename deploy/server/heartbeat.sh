#!/usr/bin/env bash
# Ping Healthchecks.io, but only while the app is answering.
set -euo pipefail

[ -n "${HEARTBEAT_URL:-}" ] || exit 0
if curl -fsS --max-time 5 --unix-socket /run/ridge/ridge.sock http://ridge/healthz >/dev/null; then
  curl -fsS --max-time 10 --retry 3 -o /dev/null "$HEARTBEAT_URL"
else
  # Tell Healthchecks.io straight away rather than waiting for the pings to run out.
  curl -fsS --max-time 10 -o /dev/null "$HEARTBEAT_URL/fail" || true
  exit 1
fi
