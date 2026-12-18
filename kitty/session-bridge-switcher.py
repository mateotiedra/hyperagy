#!/usr/bin/env python3
"""
Kitty overlay switcher for ~/.omp/agent/session-bridge/*.json (omp + agy sessions).
Launched via:
  map ctrl+shift+space launch --type=overlay --allow-remote-control ~/.config/kitty/session-bridge-switcher.py @active-kitty-window-id
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import termios
import tty
from pathlib import Path
from typing import Any, Iterator

SESSIONS_DIR = Path.home() / ".omp" / "agent" / "session-bridge"
AGY_PINS_FILE = Path.home() / ".gemini" / "antigravity-cli" / "session-pins.json"
OMP_PINS_FILE = Path.home() / ".omp" / "agent" / "session-pins.json"
STATE_ORDER = {"waiting": 0, "working": 1, "idle": 2}
STATE_ICON = {"waiting": "🔔", "working": "🚀", "idle": "💤"}


def _read_pin_file(path: Path) -> set[str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return set()
    if not isinstance(data, list):
        return set()
    return {item.strip() for item in data if isinstance(item, str) and item.strip()}


def load_pinned_ids(
    agy_pins_path: Path | None = None,
    omp_pins_path: Path | None = None,
) -> set[str]:
    """Return the combined set of pinned session IDs from agy and omp pin files."""
    agy_path = agy_pins_path or Path(
        os.environ.get("HYPERAGY_PINS_FILE") or AGY_PINS_FILE
    )
    omp_path = omp_pins_path or Path(
        os.environ.get("HYPERAGY_OMP_PINS_FILE") or OMP_PINS_FILE
    )
    return _read_pin_file(agy_path) | _read_pin_file(omp_path)


def is_entry_pinned(entry: dict[str, Any], pinned_ids: set[str]) -> bool:
    """Return True if a session-bridge entry matches a pinned agy or omp session ID."""
    if not pinned_ids:
        return False
    for key in ("agyConversationId", "sessionId"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip() in pinned_ids:
            return True
    return False


def format_entry_line(
    idx: int,
    entry: dict[str, Any],
    home: str,
    *,
    pinned: bool = False,
) -> str:
    """Format a single fzf line for a session-bridge entry."""
    state = entry.get("state", "idle")
    icon = STATE_ICON.get(state, "💤")
    name = entry.get("sessionName") or f"pid-{entry.get('pid')}"
    elapsed = format_elapsed(entry.get("waitingSince")) if state == "waiting" else ""
    elapsed_part = f" ({elapsed})" if elapsed else ""
    cwd = str(entry.get("cwd") or "")
    if cwd == home:
        cwd = "~"
    elif cwd.startswith(home + "/"):
        cwd = "~" + cwd[len(home) :]
    pin_prefix = "📌 " if pinned else ""
    return f"{idx}\t{icon} {pin_prefix}{name}{elapsed_part} — {cwd}"


def read_proc_info(pid: int) -> tuple[str, str, int, int] | None:
    """Return (comm, state, ppid, starttime) from /proc/<pid>/stat."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        open_p = raw.find("(")
        close_p = raw.rfind(")")
        if open_p < 0 or close_p < 0:
            return None
        comm = raw[open_p + 1 : close_p]
        fields = raw[close_p + 2 :].split()
        return comm, fields[0], int(fields[1]), int(fields[19])
    except Exception:
        return None


def read_start_time(pid: int) -> int | None:
    info = read_proc_info(pid)
    return info[3] if info is not None else None


def is_pid_alive(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False
    info = read_proc_info(pid)
    if info is not None and info[1] in ("Z", "X"):
        return False
    return True


def _unlink_session_files(state_path: Path, pid: int | None = None) -> None:
    state_path.unlink(missing_ok=True)
    if pid is not None:
        (state_path.parent / f".{pid}.lock").unlink(missing_ok=True)


@contextmanager
def _lock_session_file(sessions_dir: Path, pid: int) -> Iterator[None]:
    sessions_dir.mkdir(parents=True, exist_ok=True)
    lock_path = sessions_dir / f".{pid}.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _write_json_atomic(state_path: Path, record: dict[str, Any]) -> None:
    tmp = state_path.with_name(f"{state_path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(record, indent=2), encoding="utf-8")
        os.replace(tmp, state_path)
    finally:
        tmp.unlink(missing_ok=True)


def nudge_agy_statusline(pid: int) -> bool:
    """Send SIGWINCH to a live agy process so it re-runs its statusLine script."""
    if pid <= 1:
        return False
    info = read_proc_info(pid)
    if info is None or info[0] != "agy" or info[1] in ("Z", "X"):
        return False
    try:
        os.kill(pid, signal.SIGWINCH)
        return True
    except Exception:
        return False


def acknowledge_agy_completion(target: dict[str, Any], sessions_dir: Path | None = None) -> bool:
    """Clear an agy completion wait on disk right after jumping to its Kitty pane."""
    pid = target.get("pid")
    if not isinstance(pid, int) or pid <= 1:
        return False
    base_dir = sessions_dir or SESSIONS_DIR
    state_path = base_dir / f"{pid}.json"
    if not state_path.exists():
        return False
    try:
        with _lock_session_file(base_dir, pid):
            if not state_path.exists():
                return False
            latest = json.loads(state_path.read_text(encoding="utf-8"))
            if (
                not isinstance(latest, dict)
                or latest.get("pid") != pid
                or latest.get("state") != "waiting"
                or latest.get("agyWaitReason") != "completion"
            ):
                return False
            latest["state"] = "idle"
            latest.pop("waitingSince", None)
            latest.pop("agyWaitReason", None)
            latest["updatedAt"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            _write_json_atomic(state_path, latest)
        nudge_agy_statusline(pid)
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
    pinned_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    if not SESSIONS_DIR.exists():
        return []
    pins = load_pinned_ids() if pinned_ids is None else pinned_ids
    entries: list[dict[str, Any]] = []
    for p in SESSIONS_DIR.glob("*.json"):
        try:
            pid = int(p.stem)
        except ValueError:
            continue
        if pid <= 1:
            _unlink_session_files(p, pid)
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except Exception:
            _unlink_session_files(p, pid)
            continue
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("pid"), int)
            or data.get("pid") != pid
            or not isinstance(data.get("state"), str)
        ):
            _unlink_session_files(p, pid)
            continue
        if not is_pid_alive(pid):
            _unlink_session_files(p, pid)
            continue
        stored_start = data.get("startTime")
        if stored_start is not None:
            actual_start = read_start_time(pid)
            if actual_start is not None and actual_start != stored_start:
                _unlink_session_files(p, pid)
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
            0 if is_entry_pinned(e, pins) else 1,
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

    pinned_ids = load_pinned_ids()
    entries = load_sessions(
        active_win_id, active_kitty_pid, active_sock, pinned_ids=pinned_ids
    )
    if not entries:
        print("No other omp/agy sessions found. Press Esc or Enter to close.")
        wait_for_dismiss()
        return

    home = str(Path.home())
    lines = [
        format_entry_line(
            idx, e, home, pinned=is_entry_pinned(e, pinned_ids)
        )
        for idx, e in enumerate(entries)
    ]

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
        proc = subprocess.run(
            ["kitty", "@", "--to", str(sock), "focus-window", "--match", f"id:{win_id}"],
            check=False,
        )
        if proc.returncode == 0:
            acknowledged = acknowledge_agy_completion(target)
            if (
                not acknowledged
                and target.get("state") == "idle"
                and isinstance(target.get("pid"), int)
            ):
                nudge_agy_statusline(target["pid"])
    if target_kpid and target_kpid != active_kitty_pid and shutil.which("hyprctl"):
        subprocess.run(
            ["hyprctl", "dispatch", "focuswindow", f"pid:{target_kpid}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )


if __name__ == "__main__":
    main()
