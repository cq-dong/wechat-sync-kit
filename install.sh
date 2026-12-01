#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_SRC="$SCRIPT_DIR/skill"
SKILL_NAME="wechat-sync-kit"

install_skill_link() {
  local target_base="$1"
  mkdir -p "$target_base"
  ln -sfn "$SKILL_SRC" "$target_base/$SKILL_NAME"
  echo "Linked skill -> $target_base/$SKILL_NAME"
}

install_skill_link "$HOME/.claude/skills"
install_skill_link "$HOME/.codex/skills"

cat <<EOF

Next steps:
1) Install Python package in your venv (Python >= 3.10):
   pip install -e "$SCRIPT_DIR"
   # Optional voice + im-mcp extras:
   pip install -e "$SCRIPT_DIR[all]"

2) Register MCP server in Claude Code / Codex (see mcp/mcp-config.example.json):
   "wechat-sync": {
     "command": "<venv>/bin/wechat-sync-mcp",
     "env": {
       "WECHAT_SYNC_ROOT": "$HOME/Library/Application Support/WeChat Sync Kit",
       "WECHAT_IM_MCP_SRC": "/path/to/im-mcp/src"
     }
   }

3) Try privacy-free demo immediately:
   wechat-sync demo
EOF
