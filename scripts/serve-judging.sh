#!/usr/bin/env bash
# Keeps ConciergeFSM up for the judging window (Feb 4 to 16, 2027), free per call:
#   * the model is off (CONCIERGE_LLM=off): every turn is answered by code, nothing is billed,
#     and the judges' script is covered by tests/test_integrity.py with the model off;
#   * written confirmations stay in the dashboard (CONFIRMATION_MODE=sim) unless .env says otherwise;
#   * uvicorn is restarted if it exits, and /healthz is polled every minute.
# It does not create the tunnel or any Twilio resource. Run it on the machine that stays on,
# next to the tunnel (docs/SETUP.md section 6), e.g. inside tmux, or from launchd / systemd.
#
#   ./scripts/serve-judging.sh            # port 8000
#   PORT=8011 ./scripts/serve-judging.sh
set -uo pipefail
cd "$(dirname "$0")/.."
PORT="${PORT:-8000}"
LOG="${LOG:-judging.log}"
[ -x .venv/bin/uvicorn ] || { echo "Run 'make install' first."; exit 1; }
set -a; [ -f .env ] && . ./.env; set +a
export CONCIERGE_LLM=off CONCIERGE_LLM_PHRASING=off
export CONFIRMATION_MODE="${CONFIRMATION_MODE:-sim}"
[ -n "${PUBLIC_HOST:-}" ] || echo "warning: PUBLIC_HOST is empty; set it to the stable tunnel host in .env" >&2
[ -n "${TWILIO_AUTH_TOKEN:-}" ] || echo "warning: TWILIO_AUTH_TOKEN is empty; Twilio signatures are not checked" >&2

( while sleep 60; do
    curl -fsS -m 5 "http://127.0.0.1:${PORT}/healthz" >/dev/null || echo "$(date -u +%FT%TZ) healthz failed" >>"$LOG"
  done ) &
WATCH=$!
trap 'kill $WATCH 2>/dev/null' EXIT

while true; do
  echo "$(date -u +%FT%TZ) starting uvicorn on :${PORT} (model off)" >>"$LOG"
  .venv/bin/uvicorn concierge.app:app --host 127.0.0.1 --port "$PORT" --workers 1 >>"$LOG" 2>&1
  echo "$(date -u +%FT%TZ) uvicorn exited with $?; restarting in 3 s" >>"$LOG"
  sleep 3
done
