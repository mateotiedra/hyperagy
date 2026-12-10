#!/usr/bin/env python3
"""
Kitty overlay switcher for ~/.omp/agent/session-bridge/*.json (omp + agy sessions).
Launched via:
  map ctrl+shift+space launch --type=overlay --allow-remote-control /home/daap/.config/kitty/session-bridge-switcher.py @active-kitty-window-id
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import termios
import tty
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SESSIONS_DIR = Path.home() / ".omp" / "agent" / "session-bridge"
STATE_ORDER = {"waiting": 0, "working": 1, "idle": 2}
STATE_ICON = {"waiting": "🔔", "working": "🚀", "idle": "💤"}


def read_start_time(pid: int) -> int | None:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        close_p = raw.rfind(")")
        if close_p < 0:
            return None
        return int(raw[close_p + 2 :].split()[19])
    except Exception:
        return None


def is_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def format_elapsed(iso_ts: str | None) -> str:
    if not iso_ts:
        return ""
    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        diff = int((datetime.now(timezone.utc) - dt).total_seconds())
        if diff < 0:
            return "just now"
        if diff < 60:
            return f"{diff}s ago"
        mins = diff // 60
        if mins < 60:
            return f"{mins}m ago"
        return f"{mins // 60}h {mins % 60}m ago"
    except Exception:
        return ""


def load_sessions(
    active_win_id: int | None,
    active_kitty_pid: int | None = None,
    active_sock: str | None = None,
) -> list[dict[str, Any]]:
    if not SESSIONS_DIR.exists():
        return []
    entries: list[dict[str, Any]] = []
    for p in SESSIONS_DIR.glob("*.json"):
        try:
            pid = int(p.stem)
        except ValueError:
            continue
        if pid <= 1:
            p.unlink(missing_ok=True)
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            p.unlink(missing_ok=True)
            continue
        if not isinstance(data.get("pid"), int) or data.get("pid") <= 1:
            p.unlink(missing_ok=True)
            continue
        if not is_pid_alive(pid):
            p.unlink(missing_ok=True)
            continue
        stored_start = data.get("startTime")
        if stored_start is not None:
            actual_start = read_start_time(pid)
            if actual_start is not None and actual_start != stored_start:
                p.unlink(missing_ok=True)
                continue
        same_win = active_win_id is not None and data.get("kittyWindowId") == active_win_id
        if same_win:
            entry_kpid = data.get("kittyPid")
            entry_sock = data.get("kittySocketPath")
            same_instance = (
                (active_kitty_pid is not None and entry_kpid == active_kitty_pid)
                or (active_sock and entry_sock == active_sock)
                or (active_kitty_pid is None and not active_sock)
            )
            if same_instance:
                continue
        entries.append(data)

    entries.sort(
        key=lambda e: (
            STATE_ORDER.get(e.get("state", "idle"), 9),
            e.get("waitingSince") or e.get("updatedAt") or "",
        )
    )
    return entries


def wait_for_dismiss() -> None:
    """Close immediately on Esc, Enter, q, Ctrl+C, or any keypress."""
    if not sys.stdin.isatty():
        return
    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        sys.stdin.read(1)
    except (EOFError, KeyboardInterrupt):
        pass
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


def main() -> None:
    active_win_id: int | None = None
    if len(sys.argv) > 1:
        try:
            active_win_id = int(sys.argv[1])
        except ValueError:
            active_win_id = None

    active_kitty_pid: int | None = None
    if os.environ.get("KITTY_PID"):
        try:
            active_kitty_pid = int(os.environ["KITTY_PID"])
        except ValueError:
            active_kitty_pid = None
    active_sock = os.environ.get("KITTY_LISTEN_ON") or (
        f"unix:/tmp/kitty-{active_kitty_pid}" if active_kitty_pid else None
    )

    entries = load_sessions(active_win_id, active_kitty_pid, active_sock)
    if not entries:
        print("No other omp/agy sessions found. Press Esc or Enter to close.")
        wait_for_dismiss()
        return

    home = str(Path.home())
    lines: list[str] = []
    for idx, e in enumerate(entries):
        state = e.get("state", "idle")
        icon = STATE_ICON.get(state, "💤")
        name = e.get("sessionName") or f"pid-{e.get('pid')}"
        elapsed = format_elapsed(e.get("waitingSince")) if state == "waiting" else ""
        elapsed_part = f" ({elapsed})" if elapsed else ""
        cwd = str(e.get("cwd") or "")
        if cwd == home:
            cwd = "~"
        elif cwd.startswith(home + "/"):
            cwd = "~" + cwd[len(home) :]
        lines.append(f"{idx}\t{icon} {name}{elapsed_part} — {cwd}")

    fzf = subprocess.run(
        [
            "fzf",
            "--reverse",
            "--border=rounded",
            "--delimiter=\t",
            "--with-nth=2..",
            "--prompt=Jump to session ❯ ",
            "--color=pointer:#c47a9b,prompt:#c47a9b,hl:#b8a0d8,hl+:#d8a3bc,border:#7d6b84,fg+:#f0e6f5",
        ],
        input="\n".join(lines),
        text=True,
        stdout=subprocess.PIPE,
    )
    if fzf.returncode != 0 or not fzf.stdout.strip():
        return

    chosen_idx = int(fzf.stdout.strip().split("\t", 1)[0])
    target = entries[chosen_idx]
    sock = target.get("kittySocketPath")
    win_id = target.get("kittyWindowId")
    target_kpid = target.get("kittyPid")
    if sock and win_id is not None:
        subprocess.run(
            ["kitty", "@", "--to", str(sock), "focus-window", "--match", f"id:{win_id}"],
            check=False,
        )
    if target_kpid and target_kpid != active_kitty_pid and shutil.which("hyprctl"):
        subprocess.run(
            ["hyprctl", "dispatch", "focuswindow", f"pid:{target_kpid}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )


if __name__ == "__main__":
    main()
