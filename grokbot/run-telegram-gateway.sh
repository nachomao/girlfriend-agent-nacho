#!/bin/bash
# Plan B launcher (tmux). Usage:
#   1. cp telegram_gateway.env.example telegram_gateway.env  # fill secrets
#   2. ./run-telegram-gateway.sh
# Stop: tmux kill-session -t gf-gateway
set -e
cd "$(dirname "$0")"
if [ ! -f telegram_gateway.env ]; then
  echo "telegram_gateway.env missing — copy the .example file and fill in the secrets." >&2
  exit 1
fi
PY="$(cd .. && pwd)/.venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3)"
tmux new-session -d -s gf-gateway \
  "set -a; . ./telegram_gateway.env; set +a; GIRLFRIEND_LIGHTWEIGHT_MEMORY=true exec $PY telegram_gateway.py 2>&1 | tee -a telegram_gateway.log"
echo "started in tmux session gf-gateway (log: telegram_gateway.log)"
