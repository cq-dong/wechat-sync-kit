#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_SRC="$SCRIPT_DIR/skill"
SKILL_NAME="wechat-sync-kit"
TARGETS=()

for arg in "$@"; do
  case "$arg" in
    --claude) TARGETS+=("$HOME/.claude/skills/$SKILL_NAME") ;;
    --codex) TARGETS+=("$HOME/.codex/skills/$SKILL_NAME") ;;
    --agents) TARGETS+=("$HOME/.agents/skills/$SKILL_NAME") ;;
    *)
      echo "Usage: $0 [--claude] [--codex] [--agents]" >&2
      exit 1
      ;;
  esac
done

if [ ${#TARGETS[@]} -eq 0 ]; then
  TARGETS=("$HOME/.claude/skills/$SKILL_NAME" "$HOME/.codex/skills/$SKILL_NAME")
fi

install_skill_link() {
  local target="$1"
  mkdir -p "$(dirname "$target")"
  if [ -L "$target" ]; then
    unlink "$target"
  elif [ -d "$target" ]; then
    echo "Skip existing directory: $target (remove manually if you want to symlink)" >&2
    return 0
  fi
  ln -s "$SKILL_SRC" "$target"
  echo "Installed $SKILL_NAME -> $target"
}

for target in "${TARGETS[@]}"; do
  install_skill_link "$target"
done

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
