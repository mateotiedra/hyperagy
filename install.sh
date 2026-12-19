#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KITTY_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/kitty"
AGY_DIR="$HOME/.gemini/antigravity-cli"
GEMINI_CONFIG_DIR="$HOME/.gemini/config"
OMP_AGENT_DIR="$HOME/.omp/agent"

echo "Installing hyperagy from $REPO_DIR..."

mkdir -p "$KITTY_DIR" "$AGY_DIR"

# 1. Symlink Kitty kitten, overlay switcher, watcher, and config snippet
ln -sfn "$REPO_DIR/kitty/app_shortcut.py" "$KITTY_DIR/app_shortcut.py"
ln -sfn "$REPO_DIR/kitty/effort_overlay.py" "$KITTY_DIR/effort_overlay.py"
ln -sfn "$REPO_DIR/kitty/model_overlay.py" "$KITTY_DIR/model_overlay.py"
ln -sfn "$REPO_DIR/kitty/worktree_overlay.py" "$KITTY_DIR/worktree_overlay.py"
ln -sfn "$REPO_DIR/kitty/resume_overlay.py" "$KITTY_DIR/resume_overlay.py"
ln -sfn "$REPO_DIR/kitty/session-bridge-switcher.py" "$KITTY_DIR/session-bridge-switcher.py"
ln -sfn "$REPO_DIR/kitty/session_bridge_watcher.py" "$KITTY_DIR/session_bridge_watcher.py"
ln -sfn "$REPO_DIR/kitty/hyperagy.conf" "$KITTY_DIR/hyperagy.conf"
chmod +x "$REPO_DIR/kitty/session-bridge-switcher.py"

# 2. Ensure kitty.conf includes hyperagy.conf
KITTY_CONF="$KITTY_DIR/kitty.conf"
touch "$KITTY_CONF"
if ! grep -Eq '^[[:space:]]*include[[:space:]]+hyperagy\.conf([[:space:]]|$)' "$KITTY_CONF"; then
    printf '\n# hyperagy — Antigravity CLI shortcuts & session switcher\ninclude hyperagy.conf\n' >> "$KITTY_CONF"
    echo "Added 'include hyperagy.conf' to $KITTY_CONF"
else
    echo "'include hyperagy.conf' already present in $KITTY_CONF"
fi

# 3. Symlink agy status line, session-bridge hook, and session pin helpers
ln -sfn "$REPO_DIR/agy/statusline.py" "$AGY_DIR/statusline.py"
ln -sfn "$REPO_DIR/agy/session-bridge-hook.py" "$AGY_DIR/session-bridge-hook.py"
ln -sfn "$REPO_DIR/agy/session_pins.py" "$AGY_DIR/session_pins.py"
ln -sfn "$REPO_DIR/agy/pin-hook.py" "$AGY_DIR/pin-hook.py"
ln -sfn "$REPO_DIR/agy/supervisor.py" "$AGY_DIR/supervisor.py"
chmod +x "$REPO_DIR/agy/statusline.py" "$REPO_DIR/agy/session-bridge-hook.py" "$REPO_DIR/agy/session_pins.py" "$REPO_DIR/agy/pin-hook.py" "$REPO_DIR/agy/supervisor.py"

# 4. Merge agy hooks config into ~/.gemini/config/hooks.json
mkdir -p "$GEMINI_CONFIG_DIR"
python3 - "$REPO_DIR/agy/hooks.json" "$GEMINI_CONFIG_DIR/hooks.json" <<'PY'
import json
import os
import sys
from pathlib import Path

src_path = Path(sys.argv[1])
dst_path = Path(sys.argv[2])

src = json.loads(src_path.read_text(encoding="utf-8"))
dst = {}
if dst_path.exists():
    try:
        loaded = json.loads(dst_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            dst = loaded
    except Exception:
        pass

for name, cfg in src.items():
    dst[name] = cfg
tmp = dst_path.with_suffix(".json.tmp")
tmp.write_text(json.dumps(dst, indent=2) + "\n", encoding="utf-8")
os.replace(tmp, dst_path)
PY
echo "Merged hyperagy hooks into $GEMINI_CONFIG_DIR/hooks.json"

# 4b. Symlink /pin, /unpin, and /supervisor skills into ~/.gemini/config/skills/
mkdir -p "$GEMINI_CONFIG_DIR/skills"
for skill_name in pin unpin supervisor; do
    SKILL_TARGET="$GEMINI_CONFIG_DIR/skills/$skill_name"
    if [ -L "$SKILL_TARGET" ]; then
        rm -f "$SKILL_TARGET"
    elif [ -d "$SKILL_TARGET" ]; then
        BACKUP="$SKILL_TARGET.bak"
        if [ -e "$BACKUP" ]; then
            BACKUP="$SKILL_TARGET.bak.$(date +%s)"
        fi
        mv "$SKILL_TARGET" "$BACKUP"
        echo "Backed up existing $SKILL_TARGET to $BACKUP"
    fi
    ln -s "$REPO_DIR/agy/skills/$skill_name" "$SKILL_TARGET"
    echo "Symlinked /$skill_name skill -> $SKILL_TARGET"
done

# 5. Optional omp session-bridge extension symlink
if [ -d "$OMP_AGENT_DIR" ]; then
    mkdir -p "$OMP_AGENT_DIR/extensions"
    OMP_EXT_TARGET="$OMP_AGENT_DIR/extensions/session-bridge"
    if [ -L "$OMP_EXT_TARGET" ]; then
        rm -f "$OMP_EXT_TARGET"
    elif [ -d "$OMP_EXT_TARGET" ]; then
        BACKUP="$OMP_EXT_TARGET.bak"
        if [ -e "$BACKUP" ]; then
            BACKUP="$OMP_EXT_TARGET.bak.$(date +%s)"
        fi
        mv "$OMP_EXT_TARGET" "$BACKUP"
        echo "Backed up existing $OMP_EXT_TARGET to $BACKUP"
    fi
    ln -s "$REPO_DIR/omp/extensions/session-bridge" "$OMP_EXT_TARGET"
    echo "Symlinked omp session-bridge extension -> $OMP_EXT_TARGET"
else
    echo "Skipped omp session-bridge extension ($OMP_AGENT_DIR not found)"
fi

# 6. Reload any running Kitty instances
reloaded=0
for sock in /tmp/kitty-*; do
    if [ -S "$sock" ]; then
        if kitten @ --to "unix:$sock" load-config 2>/dev/null; then
            echo "Reloaded Kitty ($sock)"
            reloaded=$((reloaded + 1))
        fi
    fi
done

echo ""
echo "Done! Installed hyperagy ($reloaded running Kitty instance(s) reloaded)."
echo ""
echo "To enable the custom status line in agy, add to $AGY_DIR/settings.json:"
echo '  "statusLine": { "type": "command", "command": "~/.gemini/antigravity-cli/statusline.py" }'
