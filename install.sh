#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KITTY_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/kitty"
AGY_DIR="$HOME/.gemini/antigravity-cli"

echo "Installing hyperagy from $REPO_DIR..."

mkdir -p "$KITTY_DIR" "$AGY_DIR"

# 1. Symlink Kitty kitten, overlay switcher, and config snippet
ln -sfn "$REPO_DIR/kitty/app_shortcut.py" "$KITTY_DIR/app_shortcut.py"
ln -sfn "$REPO_DIR/kitty/effort_overlay.py" "$KITTY_DIR/effort_overlay.py"
ln -sfn "$REPO_DIR/kitty/session-bridge-switcher.py" "$KITTY_DIR/session-bridge-switcher.py"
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

# 3. Symlink agy status line and session-bridge hook
ln -sfn "$REPO_DIR/agy/statusline.py" "$AGY_DIR/statusline.py"
ln -sfn "$REPO_DIR/agy/session-bridge-hook.py" "$AGY_DIR/session-bridge-hook.py"
chmod +x "$REPO_DIR/agy/statusline.py" "$REPO_DIR/agy/session-bridge-hook.py"

# 4. Reload any running Kitty instances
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
