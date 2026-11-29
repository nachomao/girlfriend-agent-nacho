#!/usr/bin/env bash
set -euo pipefail

# One-command installer for xAI Grok Bot cloud Linux environment
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORKFLOWS_DIR="${GROKBOT_WORKFLOWS_DIR:-$HOME/agent-data/workflows}"
DATA_DIR="${GIRLFRIEND_AGENT_DATA:-$HOME/.girlfriend-agent}"
TEMPLATE="${1:-gentle}"
NICKNAME="${2:-}"

echo "[1/4] Installing lightweight dependencies (no PyTorch/ChromaDB required)..."
python3 -m pip install --quiet -r "$REPO_DIR/requirements-grokbot.txt"

echo "[2/4] Installing Grok Bot Skills into $WORKFLOWS_DIR ..."
mkdir -p "$WORKFLOWS_DIR"
for skill in gf-soul-chat gf-soul-planner gf-soul-reflect gf-soul-manage; do
  rm -rf "$WORKFLOWS_DIR/$skill"
  cp -R "$REPO_DIR/grokbot/skills/$skill" "$WORKFLOWS_DIR/$skill"
  # Rewrite default ~/girlfriend-agent path to actual REPO_DIR if different
  if [ "$REPO_DIR" != "$HOME/girlfriend-agent" ]; then
    sed -i "s|~/girlfriend-agent|$REPO_DIR|g" "$WORKFLOWS_DIR/$skill/SKILL.md"
  fi
done

echo "[3/4] Initializing girlfriend-soul state in $DATA_DIR (template=$TEMPLATE)..."
export GIRLFRIEND_AGENT_DATA="$DATA_DIR"
export GIRLFRIEND_LIGHTWEIGHT_MEMORY="true"
if [ -n "$NICKNAME" ]; then
  python3 "$REPO_DIR/grokbot/gf_soul_cli.py" init --template "$TEMPLATE" --nickname "$NICKNAME"
else
  python3 "$REPO_DIR/grokbot/gf_soul_cli.py" init --template "$TEMPLATE"
fi

echo "[4/4] Running smoke check..."
python3 "$REPO_DIR/grokbot/gf_soul_cli.py" status > /dev/null
echo "Done! Skills installed in $WORKFLOWS_DIR"
echo "Next steps:"
echo "  1. Paste grokbot/BOT_INSTRUCTIONS.md into your Grok Bot Profile Instructions."
echo "  2. Create the Routines from grokbot/ROUTINES.md in Grok Bot."
