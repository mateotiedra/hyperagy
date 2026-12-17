#!/usr/bin/env python3
"""
Antigravity CLI hook handler for omp session-bridge.

Updates ~/.omp/agent/session-bridge/<agy_pid>.json on:
- PreToolUse (ask_question): mark state="waiting" (user must answer)
- PostToolUse (ask_question): mark state="working"
- Stop: keep state="working" when fullyIdle is false or terminationReason is
  TERMINAL_STEP_TYPE, mark state="idle" on USER_CANCELED, otherwise mark
  state="waiting" if Kitty window is unfocused, else "idle".
Hooks from foreign/subagent conversations are ignored without mutating root state.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterator

SESSIONS_DIR = Path.home() / ".omp" / "agent" / "session-bridge"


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


def read_proc_stat(pid: int) -> tuple[str, int, int] | None:
    info = read_proc_info(pid)
    if info is None:
        return None
    comm, _state, ppid, start = info
    return comm, ppid, start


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


def find_agy_process() -> tuple[int, int] | None:
    """Walk up PPID chain to find the enclosing `agy` process (never PID <= 1)."""
    pid = os.getppid()
    for _ in range(16):
        if pid <= 1:
            return None
        info = read_proc_info(pid)
        if not info:
            return None
        comm, _state, ppid, start = info
        if comm == "agy":
            return pid, start
        if ppid <= 1 or ppid == pid:
            return None
        pid = ppid
    return None


def find_existing_bridge_for_window(sock: str, win_id: int) -> tuple[int, int | None] | None:
    """Fallback when a hook is reparented: match an existing live bridge file for this Kitty pane."""
    if not SESSIONS_DIR.exists():
        return None
    best: tuple[str, int, int | None] | None = None
    for p in SESSIONS_DIR.glob("*.json"):
        try:
            pid = int(p.stem)
        except ValueError:
            continue
        if not is_pid_alive(pid):
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if data.get("pid") != pid:
            continue
        if data.get("kittySocketPath") != sock or data.get("kittyWindowId") != win_id:
            continue
        stored_start = data.get("startTime")
        if stored_start is not None:
            info = read_proc_info(pid)
            if info is not None and info[3] != stored_start:
                continue
        updated = str(data.get("updatedAt") or "")
        if best is None or updated > best[0]:
            best = (updated, pid, stored_start if isinstance(stored_start, int) else None)
    return (best[1], best[2]) if best is not None else None


@contextmanager
def lock_session_file(pid: int) -> Iterator[None]:
    """Serialize read-modify-write updates for a session bridge file."""
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    lock_path = SESSIONS_DIR / f".{pid}.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def write_json_atomic(state_path: Path, record: dict[str, Any]) -> None:
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_name(f"{state_path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(record, indent=2), encoding="utf-8")
        os.replace(tmp, state_path)
    finally:
        tmp.unlink(missing_ok=True)


def query_kitty_focused(socket_path: str, window_id: int) -> bool | None:
    try:
        proc = subprocess.run(
            ["kitty", "@", "--to", socket_path, "ls", "--match", f"id:{window_id}"],
            capture_output=True,
            text=True,
            timeout=0.8,
        )
        if proc.returncode != 0:
            return None
        for osw in json.loads(proc.stdout):
            for tab in osw.get("tabs", []):
                for win in tab.get("windows", []):
                    if win.get("id") == window_id:
                        chain = [osw.get("is_focused"), tab.get("is_focused"), win.get("is_focused")]
                        if any(v is False for v in chain):
                            return False
                        return True if all(v is True for v in chain) else None
    except Exception:
        return None
    return None


def emit_ok(event: str) -> None:
    if event == "PreToolUse":
        sys.stdout.write('{"decision": "allow"}\n')
    else:
        sys.stdout.write("{}\n")


def is_foreign_conversation(prev: dict[str, Any], hook_conv_id: str) -> bool:
    """Return True when a hook's conversationId belongs to a different (e.g. subagent) conversation."""
    conv_id = hook_conv_id.strip()
    if not conv_id:
        return False
    root_conv_id = str(prev.get("agyConversationId") or "").strip()
    if root_conv_id:
        return conv_id != root_conv_id
    prev_session_id = str(prev.get("sessionId") or "").strip()
    if prev_session_id and not prev_session_id.startswith("agy-"):
        return not conv_id.startswith(prev_session_id)
    return False


def main() -> None:
    try:
        raw = sys.stdin.read()
        payload: dict[str, Any] = json.loads(raw) if raw.strip() else {}
    except Exception:
        payload = {}

    event = str(payload.get("hookEventName") or "")

    wid = os.environ.get("KITTY_WINDOW_ID")
    sock = os.environ.get("KITTY_LISTEN_ON")
    kpid = os.environ.get("KITTY_PID")
    if not (wid and sock and kpid):
        emit_ok(event)
        return

    try:
        win_id = int(wid)
        kitty_pid = int(kpid)
    except ValueError:
        emit_ok(event)
        return

    agy_proc = find_agy_process()
    if agy_proc is None:
        agy_proc = find_existing_bridge_for_window(sock, win_id)
    if agy_proc is None:
        emit_ok(event)
        return

    if event not in ("PreToolUse", "PostToolUse", "Stop"):
        emit_ok(event)
        return

    agy_pid, agy_start = agy_proc
    state_path = SESSIONS_DIR / f"{agy_pid}.json"

    try:
        with lock_session_file(agy_pid):
            prev: dict[str, Any] = {}
            try:
                if state_path.exists():
                    prev = json.loads(state_path.read_text(encoding="utf-8"))
            except Exception:
                prev = {}

            now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            conv_id = str(payload.get("conversationId") or "").strip()
            if is_foreign_conversation(prev, conv_id):
                emit_ok(event)
                return

            new_state = prev.get("state", "idle")
            waiting_since = prev.get("waitingSince")
            wait_reason = prev.get("agyWaitReason")

            if event == "PreToolUse":
                new_state = "waiting"
                waiting_since = now_iso
                wait_reason = "ask_question"
            elif event == "PostToolUse":
                new_state = "working"
                waiting_since = None
                wait_reason = None
            elif event == "Stop":
                fully_idle = payload.get("fullyIdle")
                term_reason = str(payload.get("terminationReason") or "").strip()
                if fully_idle is False or term_reason == "TERMINAL_STEP_TYPE":
                    new_state = "working"
                    waiting_since = None
                    wait_reason = None
                elif term_reason == "USER_CANCELED":
                    new_state = "idle"
                    waiting_since = None
                    wait_reason = None
                else:
                    focused = query_kitty_focused(sock, win_id)
                    if focused is False:
                        new_state = "waiting"
                        if prev.get("state") != "waiting" or not waiting_since:
                            waiting_since = now_iso
                        wait_reason = "completion"
                    else:
                        new_state = "idle"
                        waiting_since = None
                        wait_reason = None

            cwd = payload.get("cwd") or prev.get("cwd") or os.getcwd()
            home = str(Path.home())
            default_name = "✦ ~" if cwd == home else f"✦ {os.path.basename(cwd) or cwd}"
            root_conv_id = str(prev.get("agyConversationId") or "").strip() or conv_id

            record: dict[str, Any] = {
                "pid": agy_pid,
                "sessionName": prev.get("sessionName") or default_name,
                "kittyWindowId": win_id,
                "kittySocketPath": sock,
                "kittyPid": kitty_pid,
                "state": new_state,
                "cwd": cwd,
                "updatedAt": now_iso,
                "sessionId": root_conv_id[:8] if root_conv_id else prev.get("sessionId") or f"agy-{agy_pid}",
            }
            if root_conv_id:
                record["agyConversationId"] = root_conv_id
            prev_title = prev.get("conversationTitle")
            if isinstance(prev_title, str):
                record["conversationTitle"] = prev_title
            if agy_start is not None:
                record["startTime"] = agy_start
            if new_state == "waiting" and waiting_since:
                record["waitingSince"] = waiting_since
            if wait_reason:
                record["agyWaitReason"] = wait_reason

            write_json_atomic(state_path, record)
    except Exception:
        pass

    emit_ok(event)


if __name__ == "__main__":
    main()
