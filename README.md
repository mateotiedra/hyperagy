<div align="center">

# ✦ hyperagy

**A Kitty-powered customization suite for [Antigravity CLI (`agy`)](https://antigravity.google).**  
*Prompt-preserving keybindings, instant thinking-level cycling, dark-sakura styling, and multi-session switching.*

[![Kitty](https://img.shields.io/badge/kitty-0.40%2B-8a63d2?style=flat-square&logo=gnometerminal&logoColor=white)](https://sw.kovidgoyal.net/kitty/)
[![Antigravity CLI](https://img.shields.io/badge/agy-Antigravity%20CLI-c47a9b?style=flat-square)](https://antigravity.google)
[![Python](https://img.shields.io/badge/python-3.10%2B-b8a0d8?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/platform-Linux-a5c2b0?style=flat-square&logo=linux&logoColor=white)](#requirements)
[![License](https://img.shields.io/badge/license-MIT-e8dce8?style=flat-square)](LICENSE)

</div>

---

```text
──────────────────────────────────────────────────────────────────────────────────────
> refactor the auth middleware without breaking existing sessions
──────────────────────────────────────────────────────────────────────────────────────
[plan]  ─12%──────────────────────|──────────────────────1M─   Gemini Neon (high)
✦ Auth Refactor > 📁 …/hyperagy ⎇ main +2 ?1  ⚡1                 1 waiting · 2/4
```

## Why `hyperagy`?

`agy` is fast in the terminal, but a few daily workflows take extra friction out of the box—typing `/model` or `/effort high` while mid-draft, cycling through execution modes just to toggle `plan`, or hunting across Kitty tabs for the agent waiting on your input.

`hyperagy` wraps `agy` directly inside **Kitty's in-process Python API** (zero subprocess latency) to give you:

- **Prompt-preserving shortcuts & manual stash** — Trigger `/model`, `/clear`, `/compact`, or `/effort` *even when you already have a multi-line draft typed*, or press `Alt+X` anytime to stash your current draft, clear the prompt, and unstash/swap it back with `Alt+X` later. Your draft is stashed from Kitty's screen buffer and restored via bracketed paste.
- **One-key thinking-level cycling (session-only)** — Press `Shift+Tab` to open a clean single-line Kitty effort slider overlay (preselected with a `medium ↔ high` first-press toggle, then cycling on extra `Shift+Tab` presses through `low → medium → high → xhigh → low` on Neon/Helium/Hydrogen or `low → medium → high → low` on Carbon/Claude) and apply the selected effort to the **current session only** on `Shift` release or `Enter` (via `/effort` on standalone models, or via `/model` Planner & Executor sliders on **Orchestrator**, clamped to each role's supported tiers), restoring `~/.gemini/antigravity-cli/settings.json` afterward and storing per-PID Orchestrator effort in `~/.cache/hyperagy/effort/<pid>.json` (while manual `/effort` or `/model` still changes the global default), without losing your draft.
- **One-key model cycling** — Press `Ctrl+P` to open a clean single-line Kitty model picker overlay (preselected to the next model in `Gemini Neon → Gemini Helium → Orchestrator`, cycling on extra `Ctrl+P` presses) and apply the selected model via `/model` on `Ctrl` release or `Enter`, without losing your draft.
- **Instant `plan` mode toggle** — Press `Ctrl+Shift+P` to jump straight into `[plan]` mode without losing your draft; press `Ctrl+Shift+P` again to return to your previous mode.
- **Dark-Sakura 2-line status bar** — Full-width dynamic context bar (color-coded by usage), mode badge, active model & thinking level (including Orchestrator Planner/Executor effort), git status (`+staged ?untracked`), active subagent count, and live cross-window session counters.
- **Live session switcher** — Press `Ctrl+Space` from anywhere in Kitty to jump straight to any active `agy` (or `omp`) session, sorted by `waiting → working → idle` (with pinned sessions first and marked `📌`).
- **Session pinning & Resume overlay (`/pin`, `/unpin`, `Alt+K`, `Alt+R`)** — Pin or unpin the active (or a target) session at the top of the resume list via `/pin [id]` / `/unpin [id]` (intercepted instantaneously at zero LLM cost by a `PreInvocation` hook) or `Alt+K`, view the `📌` badge in the status line and `Ctrl+Space` switcher, and press `Alt+R` to open a searchable Dark-Sakura Resume overlay (`Pinned` / `Recent`) to resume in place or open in a new Kitty tab (`Alt+Enter`).
- **Automatic Kitty tab titles** — Kitty tabs automatically track the active `agy` conversation subject while preserving manual tab renames.
- **Parallel Git worktree launcher** — Press `Alt+W` in `agy` to open a Kitty overlay listing sibling Git worktrees with live `agy`/`omp` occupancy indicators, choose a base branch (current branch, `main` synced with `origin/main`, or any other branch), create a new branch, and launch `agy` in a new Kitty tab (or switch the current worktree in place).
- **Zero interference outside `agy`** — Every shortcut checks the foreground process and passes the original key through untouched in `zsh`, `vim`, `tmux`, or when an `agy` overlay is already open.

---

## Default Shortcuts

| Shortcut | Action in `agy` | Outside `agy` / In Overlay |
| :--- | :--- | :--- |
| **`Ctrl + M`** | Open `/model` picker *(stashes & restores draft)* | Normal `Ctrl+M` |
| **`Ctrl + Shift + P`** | Toggle `[plan]` mode *(remembers previous mode)* | Normal `Ctrl+Shift+P` |
| **`Ctrl + P`** | Cycle models (`Neon → Helium → Orchestrator`) *(stashes & restores draft)* | Normal `Ctrl+P` |
| **`Shift + Tab`** | Cycle thinking level for the current session only (`/effort <next>` or Orchestrator `/model`) *(stashes & restores draft)* | Normal `Shift+Tab` |
| **`Ctrl + L`** | Run `/clear` *(stashes & restores draft)* | Normal `Ctrl+L` |
| **`Alt + S`** | Run `/compact` *(prepends `/compact ` to existing draft as context)* | Normal `Alt+S` |
| **`Alt + X`** | Stash / unstash / swap prompt draft | Normal `Alt+X` *(also when prompt & stash are empty)* |
| **`Alt + W`** | Open Git worktree picker & launch `agy` on a synced branch | Normal `Alt+W` *(e.g., `omp`'s own `Alt+W` extension)* |
| **`Alt + K`** | Toggle pin (`📌`) on the active `agy` session | Normal `Alt+K` |
| **`Alt + R`** | Open Kitty Resume overlay (pinned sessions first) | Normal `Alt+R` |
| **`Alt + C`** | Switch to `Gemini Helium (medium)` and send `commit all` | Normal `Alt+C` |
| **`Ctrl + Space`** | Open Kitty overlay switcher for all live sessions | Same (global Kitty overlay) |

---

## Requirements

- **Linux** with [Kitty](https://sw.kovidgoyal.net/kitty/) (`allow_remote_control yes` + `listen_on unix:/tmp/kitty-{kitty_pid}`)
- **Python 3.10+** (standard library only — zero external dependencies)
- **Antigravity CLI (`agy`)**
- **`fzf`** (used by the `Ctrl+Space` Kitty session switcher overlay)
- **Optional:** [Oh My Pi (`omp`)](https://github.com/can1357/oh-my-pi) & [Bun](https://bun.sh/) if using the `omp` session-bridge extension (`/sheesh` + tests)

---

## Quick Start

```bash
git clone https://github.com/mateotiedra/hyperagy.git
cd hyperagy
./install.sh
```

`install.sh` is idempotent and:
1. Symlinks the Kitty kittens, session switcher, and `hyperagy.conf` into `~/.config/kitty/`.
2. Appends `include hyperagy.conf` to `~/.config/kitty/kitty.conf` (if not already present).
3. Symlinks `statusline.py`, `session-bridge-hook.py`, `session_pins.py`, and `pin-hook.py` into `~/.gemini/antigravity-cli/`, merges `agy/hooks.json` into `~/.gemini/config/hooks.json`, and symlinks `/pin` and `/unpin` skills into `~/.gemini/config/skills/`.
4. Symlinks `omp/extensions/session-bridge` into `~/.omp/agent/extensions/session-bridge` (when `~/.omp/agent` exists).
5. Reloads all running Kitty instances via `kitten @ load-config`.

### Enable the Dark-Sakura Status Line

Add the following to `~/.gemini/antigravity-cli/settings.json`:

```json
{
  "statusLine": {
    "type": "command",
    "command": "~/.gemini/antigravity-cli/statusline.py"
  }
}
```

Then restart `agy` (or run `/statusline enable`).

---

## Extending: Add Your Own Shortcuts in One Line

`kitty/app_shortcut.py` is a general, parameterized Kitty kitten. Adding a new shortcut only takes **one line** in [`kitty/hyperagy.conf`](kitty/hyperagy.conf):

```conf
map <shortcut> kitten app_shortcut.py <apps> <fallback_key> <mode> [payload...]
```

| Parameter | Description |
| :--- | :--- |
| `apps` | Comma-separated foreground executable names (e.g. `agy` or `agy,omp`) |
| `fallback_key` | Key forwarded normally when none of `apps` is in the foreground |
| `mode` | Action mode (see table below) |
| `payload` | Command, text, mode name, or key chords |

### Supported Modes

| Mode | Behavior | Example |
| :--- | :--- | :--- |
| `stash-cmd` | Stash draft → clear prompt → run payload + `Enter` → restore draft | `map ctrl+m kitten app_shortcut.py agy ctrl+m stash-cmd /model` |
| `prepend-cmd` | If prompt has text, prepend `<payload> ` and submit; otherwise run payload + `Enter` | `map alt+s kitten app_shortcut.py agy alt+s prepend-cmd /compact` |
| `cmd` | Inject payload + `Enter` directly | `map alt+u kitten app_shortcut.py agy alt+u cmd /usage` |
| `agy-mode` | Step `Shift+Tab` to target mode (or toggle back if already active) | `map ctrl+shift+p kitten app_shortcut.py agy ctrl+shift+p agy-mode plan` |
| `agy-cycle-model` | Open Kitty model picker overlay and apply selected model (`\|`-separated) via `/model` (with draft stash) | `map ctrl+p kitten app_shortcut.py agy ctrl+p agy-cycle-model Gemini Neon\|Gemini Helium\|Orchestrator` |
| `agy-send-with-model` | Switch to `<model>\|<effort>\|<message>` (skipping `/model` or `/effort` if already active) and send `<message>` | `map alt+c kitten app_shortcut.py agy alt+c agy-send-with-model Gemini Helium\|medium\|commit all` |
| `agy-cycle-effort` | Open Kitty effort slider overlay and apply selected level to the current session only via `/effort` or Orchestrator `/model` (restoring `settings.json`, with draft stash) | `map shift+tab kitten app_shortcut.py agy shift+tab agy-cycle-effort` |
| `agy-stash` | Toggle-stash current prompt draft (stash, unstash, or swap) | `map alt+x kitten app_shortcut.py agy alt+x agy-stash` |
| `agy-worktree` | Open Git worktree picker overlay, sync `main`, create branch, and launch `agy` in a new Kitty tab | `map alt+w kitten app_shortcut.py agy alt+w agy-worktree` |
| `agy-pin` | Toggle pin (`📌`) on the active `agy` session | `map alt+k kitten app_shortcut.py agy alt+k agy-pin` |
| `agy-resume` | Open Kitty Resume overlay with pinned sessions at the top | `map alt+r kitten app_shortcut.py agy alt+r agy-resume` |
| `agy-overlay` | Launch an external overlay script with `HYPERAGY_APP_PID`, `HYPERAGY_APP_CWD`, and `HYPERAGY_KITTY_WINDOW_ID` | `map alt+o kitten app_shortcut.py agy alt+o agy-overlay ~/.local/bin/my-overlay` |
| `text` | Inject text without pressing `Enter` | `map alt+g kitten app_shortcut.py agy alt+g text /goal` |
| `key` | Send one or more key chords via Kitty's `send_key` | `map alt+k kitten app_shortcut.py agy alt+k key ctrl+l` |

### Per-PID Status-Line Badges

`agy/statusline.py` reads optional JSON badge files from `~/.cache/hyperagy/badges/<agy_pid>/*.json` (override with `HYPERAGY_BADGES_DIR`) so local plugins or tools can display per-session pills alongside the git and subagent indicators:

```json
{
  "pid": 12345,
  "startTime": 987654,
  "text": "★ env",
  "color": "blue",
  "order": 10
}
```

Supported `color` values are `accent`, `pink`, `rose`, `mauve` (default), `blue`, `green`, `peach`, `red`, `text`, and `muted`. ANSI escapes and control characters are stripped, `startTime` guards against PID reuse, and `session_bridge_watcher.py` automatically prunes stale badge directories when an `agy` process exits.

---

## How It Works

- **In-process Kitty kitten (`@result_handler(no_ui=True)`)** — Runs directly inside Kitty's boss process with sub-millisecond latency instead of spawning a shell/Python process per keypress.
- **Screen-buffer prompt stashing** — Reads `agy`'s prompt box from `window.as_text()` (skipping trailing blank terminal rows and ignoring dim ANSI placeholder text), clears safely using `down` + `ctrl+e` + `\x7f` (never `Ctrl+D`), watches via `kitty.fast_data_types.add_timer` until the overlay closes, and restores multi-line drafts with `window.paste_text()` (bracketed paste, no accidental submit).
- **Persistent state on `boss`** — Because Kitty executes custom `.py` kittens in a fresh globals dict on every keypress, pending stash timers, previous modes, and optimistic effort state are stored per-window on `boss`.
- **Session bridge** — `agy` (`statusline.py` + `session-bridge-hook.py`) and `omp` (`omp/extensions/session-bridge`) publish live session metadata (`waiting`, `working`, `idle`, Kitty window ID & socket) to `~/.omp/agent/session-bridge/<pid>.json`, powering the status bar counter, `omp`'s `/sheesh` & below-editor widget, and Kitty's `Ctrl+Space` overlay switcher.

---

## Session Bridge (`agy` ↔ `omp` ↔ Kitty)

All active `agy` and `omp` sessions share a lightweight file-based protocol at `~/.omp/agent/session-bridge/<pid>.json`:

- **`agy` integration (`agy/statusline.py`, `agy/session-bridge-hook.py`, `agy/hooks.json`)**:
  - `statusline.py` tracks live `working`, `idle`, and `waiting` states, detects whether the session's Kitty pane is focused, cleans stale PIDs via `/proc/<pid>/stat` start-time checks, and renders `<N> waiting · <working>/<total>` on line 2.
  - `session-bridge-hook.py` hooks `PreToolUse` / `PostToolUse` (`ask_question`) and `Stop` so unanswered prompts stay marked `waiting` even when focused.
- **`omp` extension (`omp/extensions/session-bridge/`)**:
  - Exposes `/sheesh` (interactive session picker), `/waiting-refresh`, `Ctrl+Space` inside `omp`, and a live right-aligned `belowEditor` widget matching `agy`'s counter.
- **Kitty overlay switcher (`kitty/session-bridge-switcher.py`) & watcher (`kitty/session_bridge_watcher.py`)**:
  - `session-bridge-switcher.py` is mapped globally to `Ctrl+Space` in `hyperagy.conf`, launching an `fzf` overlay sorted by `waiting → working → idle` that focuses the target Kitty window across tabs and OS windows.
  - `session_bridge_watcher.py` acknowledges completion waits on focus, cleans up closed/stale sessions and badges, and automatically syncs Kitty tab titles to the active `agy` conversation subject (preserving manual renames).

---

## Repository Structure

```text
hyperagy/
├── kitty/
│   ├── app_shortcut.py             # Parameterized in-process Kitty kitten for agy shortcuts
│   ├── effort_overlay.py           # Single-line Kitty overlay effort slider
│   ├── hyperagy.conf               # Kitty keybinding snippet (included from kitty.conf)
│   ├── model_overlay.py            # Single-line Kitty overlay model picker
│   ├── worktree_overlay.py         # Kitty overlay Git worktree picker & branch launcher
│   ├── resume_overlay.py           # Kitty overlay session resume picker (pinned first)
│   └── session-bridge-switcher.py  # Ctrl+Space overlay to jump between live sessions
├── agy/
│   ├── hooks.json                    # Lifecycle hook config (PreToolUse/PostToolUse/Stop/PreInvocation)
│   ├── pin-hook.py                   # Instant zero-token PreInvocation hook for /pin and /unpin
│   ├── session_pins.py               # Persistent session pin store & conversation summary reader
│   ├── skills/                       # /pin and /unpin user skills
│   ├── statusline.py                 # Dark-Sakura 2-line status bar + session-bridge publisher
│   └── session-bridge-hook.py        # Hook handler for waiting/working/idle session states
├── omp/
│   └── extensions/
│       └── session-bridge/           # Oh My Pi TypeScript extension (/sheesh, widget, Ctrl+Space)
├── tests/
│   ├── test_app_shortcut.py          # Stdlib unittest suite for prompt, status & effort logic
│   ├── test_session_bridge.py        # Stdlib unittest suite for hook, hooks.json & switcher
│   ├── test_session_pins.py          # Stdlib unittest suite for /pin, /unpin, hook & resume overlay
│   └── test_worktree_overlay.py      # Stdlib unittest suite for worktree discovery, sync & overlay
├── install.sh                      # Idempotent symlink installer + live Kitty reload
└── LICENSE                         # MIT
```

---

## Development & Tests

Run the unit test suites:

```bash
python3 -m unittest discover -s tests -v
bun test omp/extensions/session-bridge
```

---

## License

[MIT](LICENSE) © Mateo Tiedra
