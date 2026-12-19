#!/usr/bin/env python3
"""
Antigravity CLI (agy) custom status line + omp session-bridge integration.

- Mirrors the user's omp dark-sakura status line layout:
    Left:  session_name > path  git(branch +staged ?untracked)  subagents
    Right: context bar (─5%───|───1M─)  thinking-icon + model  mode  vim-mode
    Line 2 (right-aligned): <N> waiting · <working>/<total>
- Publishes this agy session to ~/.omp/agent/session-bridge/<pid>.json so both
  omp (/sheesh, widget) and agy share live inter-session awareness across Kitty.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import importlib.util
import json
import os
import re
import subprocess
import sys
import unicodedata
from pathlib import Path
from typing import Any, Iterator

SESSIONS_DIR = Path.home() / ".omp" / "agent" / "session-bridge"
BADGES_DIR = Path(
    os.environ.get("HYPERAGY_BADGES_DIR") or (Path.home() / ".cache" / "hyperagy" / "badges")
)
EFFORT_DIR = Path(
    os.environ.get("HYPERAGY_EFFORT_DIR") or (Path.home() / ".cache" / "hyperagy" / "effort")
)
SETTINGS_PATH = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
_EFFORT_PAREN_RE = re.compile(r"\((none|minimal|low|medium|high|xhigh|max)\)\s*$", re.I)
_EFFORT_SUFFIX_RE = re.compile(r"-(none|minimal|low|medium|high|xhigh|max)$", re.I)

# Terminal Pink ASCII background palette (#c47a9b + #b8a0d8)
RESET = "\033[0m"
DIM = "\033[2m"
BOLD = "\033[1m"

C_ACCENT = "\033[38;2;216;143;176m"    # #d88fb0 lifted terminal pink (waiting)
C_PINK = "\033[38;2;196;122;155m"      # #c47a9b exact ASCII tint (model, ctx)
C_ROSE = "\033[38;2;216;163;188m"      # #d8a3bc soft tint (title, vim)
C_MAUVE = "\033[38;2;184;160;216m"     # #b8a0d8 exact ASCII tint2 (mode, git, path)
C_BLUE = "\033[38;2;184;160;216m"      # #b8a0d8 exact ASCII tint2 (path)
C_GREEN = "\033[38;2;165;194;176m"     # #a5c2b0 muted sage (git staged)
C_PEACH = "\033[38;2;216;156;148m"     # #d89c94 dusty rose-peach (warn / untracked)
C_RED = "\033[38;2;216;104;132m"       # #d86884 deep dusty crimson (high ctx)
C_TEXT = "\033[38;2;232;220;232m"      # #e8dce8 lavender-white foreground
C_MUTED = "\033[38;2;125;107;132m"     # #7d6b84 muted plum
C_BAR_EMPTY = "\033[38;2;79;68;88m"    # #4f4458 subtle bar track

ANSI_RE = re.compile(r"\033\[[0-9;]*m")

_BADGE_COLORS: dict[str, str] = {
    "accent": C_ACCENT,
    "pink": C_PINK,
    "rose": C_ROSE,
    "mauve": C_MAUVE,
    "blue": C_BLUE,
    "green": C_GREEN,
    "peach": C_PEACH,
    "red": C_RED,
    "text": C_TEXT,
    "muted": C_MUTED,
}
_BADGE_MAX_LEN = 40
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

EFFORT_ICONS = {
    "none": "◌",
    "minimal": "◌",
    "low": "○",
    "medium": "◐",
    "high": "●",
    "xhigh": "◉",
    "max": "◉",
}


def visible_len(s: str) -> int:
    clean = ANSI_RE.sub("", s)
    width = 0
    for ch in clean:
        eaw = unicodedata.east_asian_width(ch)
        if unicodedata.combining(ch):
            continue
        width += 2 if eaw in ("W", "F") else 1
    return width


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
        state = fields[0]
        ppid = int(fields[1])
        starttime = int(fields[19])
        return comm, state, ppid, starttime
    except Exception:
        return None


def read_proc_stat(pid: int) -> tuple[str, int, int] | None:
    """Return (comm, ppid, starttime) from /proc/<pid>/stat."""
    info = read_proc_info(pid)
    if info is None:
        return None
    comm, _state, ppid, starttime = info
    return comm, ppid, starttime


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


def find_existing_bridge_for_window(sock: str, win_id: int) -> tuple[int, int | None] | None:
    """Fallback when statusline is reparented: match an existing live bridge file for this Kitty pane."""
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


def capture_kitty_env() -> tuple[int, str, int] | None:
    wid = os.environ.get("KITTY_WINDOW_ID")
    sock = os.environ.get("KITTY_LISTEN_ON")
    kpid = os.environ.get("KITTY_PID")
    if not wid or not sock or not kpid:
        return None
    try:
        return int(wid), sock, int(kpid)
    except ValueError:
        return None


def _normalize_title(raw: Any) -> str:
    """Strip ANSI/control sequences and collapse whitespace for safe tab title syncing."""
    if not isinstance(raw, str):
        return ""
    cleaned = ANSI_RE.sub("", raw)
    cleaned = cleaned.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    cleaned = _CONTROL_CHAR_RE.sub("", cleaned)
    return " ".join(cleaned.split()).strip()


def notify_kitty_title_change(socket_path: str, window_id: int, title: str) -> bool:
    """Notify the Kitty watcher via a window user var when conversationTitle changes."""
    if socket_path.startswith("unix:") and not os.path.exists(socket_path[5:]):
        return False
    var_arg = f"hyperagy_title={title}" if title else "hyperagy_title"
    try:
        proc = subprocess.run(
            [
                "kitty",
                "@",
                "--to",
                socket_path,
                "set-user-vars",
                "--match",
                f"id:{window_id}",
                "--",
                var_arg,
            ],
            capture_output=True,
            text=True,
            timeout=0.4,
        )
        return proc.returncode == 0
    except Exception:
        return False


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
        os_windows = json.loads(proc.stdout)
        for osw in os_windows:
            for tab in osw.get("tabs", []):
                for win in tab.get("windows", []):
                    if win.get("id") == window_id:
                        chain = [
                            osw.get("is_focused"),
                            tab.get("is_focused"),
                            win.get("is_focused"),
                        ]
                        if any(v is False for v in chain):
                            return False
                        return True if all(v is True for v in chain) else None
    except Exception:
        return None
    return None


def _positive_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def has_active_background_work(payload: dict[str, Any]) -> bool:
    """Return True when background tasks, queued inputs, or subagents are still active."""
    if _positive_int(payload.get("task_count")) > 0:
        return True
    if _positive_int(payload.get("pending_input_count")) > 0:
        return True
    subagents = payload.get("subagents")
    if isinstance(subagents, list):
        for sub in subagents:
            if isinstance(sub, dict) and sub.get("status") in ("running", "waiting"):
                return True
    return False


def sync_session_bridge(payload: dict[str, Any]) -> tuple[int, int, int] | None:
    """
    Update ~/.omp/agent/session-bridge/<agy_pid>.json and return
    (waiting_count, working_count, total_count) across all live sessions.
    """
    kitty = capture_kitty_env()
    if not kitty:
        return None

    win_id, sock, kpid = kitty
    agy_proc: tuple[int, int | None] | None = find_agy_process()
    if agy_proc is None:
        agy_proc = find_existing_bridge_for_window(sock, win_id)
    if agy_proc is not None:
        agy_pid, agy_start = agy_proc
        state_path = SESSIONS_DIR / f"{agy_pid}.json"
        title = _normalize_title(payload.get("conversation_title"))
        title_changed = False

        try:
            with lock_session_file(agy_pid):
                prev: dict[str, Any] = {}
                try:
                    if state_path.exists():
                        prev = json.loads(state_path.read_text(encoding="utf-8"))
                except Exception:
                    prev = {}

                prev_state = prev.get("state", "idle")
                prev_waiting_since = prev.get("waitingSince")
                prev_wait_reason = prev.get("agyWaitReason")
                prev_title = _normalize_title(prev.get("conversationTitle"))
                title_changed = title != prev_title

                agent_state = str(payload.get("agent_state") or "idle")
                tool_confirm = bool(payload.get("tool_confirmation_pending"))
                bg_active = has_active_background_work(payload)
                now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

                new_state = prev_state
                waiting_since = prev_waiting_since
                wait_reason = prev_wait_reason

                if tool_confirm or agent_state == "reviewing":
                    new_state = "waiting"
                    wait_reason = "input"
                    if prev_state != "waiting" or not waiting_since:
                        waiting_since = now_iso
                elif agent_state in ("working", "tool_use", "thinking", "planning"):
                    # Preserve hook-marked ask_question waiting state while tool_use is active
                    if prev_state == "waiting" and prev_wait_reason == "ask_question" and agent_state == "tool_use":
                        new_state = "waiting"
                    else:
                        new_state = "working"
                        waiting_since = None
                        wait_reason = None
                elif agent_state == "cancelled":
                    new_state = "idle"
                    waiting_since = None
                    wait_reason = None
                elif agent_state in ("idle", "error", "completed"):
                    if prev_state == "working":
                        if agent_state == "idle" and bg_active:
                            new_state = "working"
                            waiting_since = None
                            wait_reason = None
                        else:
                            # Only the Stop hook marks completion waiting; statusline idle ticks
                            # can fire transiently mid-turn before the agent actually stops.
                            new_state = "idle"
                            waiting_since = None
                            wait_reason = None
                    elif prev_state == "waiting":
                        if prev_wait_reason == "input":
                            # Confirmation resolved and returned to idle
                            new_state = "idle"
                            waiting_since = None
                            wait_reason = None
                        else:
                            focused = query_kitty_focused(sock, win_id)
                            if focused is True:
                                new_state = "idle"
                                waiting_since = None
                                wait_reason = None
                            elif prev_wait_reason == "ask_question":
                                # Tool ended without PostToolUse (e.g. cancelled); allow focus ack
                                wait_reason = "completion"
                    else:
                        new_state = "idle"
                        waiting_since = None
                        wait_reason = None

                cwd = (
                    payload.get("cwd")
                    or (payload.get("workspace") or {}).get("current_dir")
                    or prev.get("cwd")
                    or os.getcwd()
                )
                if title:
                    session_name = f"✦ {title}"
                else:
                    home = str(Path.home())
                    session_name = "✦ ~" if cwd == home else f"✦ {os.path.basename(cwd) or cwd}"

                has_conv_field = "conversation_id" in payload or "session_id" in payload
                conv_id = str(payload.get("conversation_id") or payload.get("session_id") or "").strip()
                if conv_id:
                    root_conv_id = conv_id
                    session_id = conv_id[:8]
                elif has_conv_field:
                    root_conv_id = ""
                    session_id = f"agy-{agy_pid}"
                else:
                    root_conv_id = str(prev.get("agyConversationId") or "").strip()
                    session_id = prev.get("sessionId") or f"agy-{agy_pid}"

                record: dict[str, Any] = {
                    "pid": agy_pid,
                    "sessionName": session_name,
                    "conversationTitle": title,
                    "kittyWindowId": win_id,
                    "kittySocketPath": sock,
                    "kittyPid": kpid,
                    "state": new_state,
                    "cwd": cwd,
                    "updatedAt": now_iso,
                    "sessionId": session_id,
                }
                if root_conv_id:
                    record["agyConversationId"] = root_conv_id
                if agy_start is not None:
                    record["startTime"] = agy_start
                if new_state == "waiting" and waiting_since:
                    record["waitingSince"] = waiting_since
                if wait_reason:
                    record["agyWaitReason"] = wait_reason

                write_json_atomic(state_path, record)
        except Exception:
            title_changed = False

        if title_changed:
            notify_kitty_title_change(sock, win_id, title)

    # Count all live sessions (omp + agy) and clean stale files
    waiting = 0
    working = 0
    total = 0
    try:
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
                st = data.get("state")
                if (
                    not isinstance(data.get("pid"), int)
                    or data.get("pid") != pid
                    or not isinstance(st, str)
                ):
                    _unlink_session_files(p, pid)
                    continue
            except FileNotFoundError:
                continue
            except Exception:
                _unlink_session_files(p, pid)
                continue

            if not is_pid_alive(pid):
                _unlink_session_files(p, pid)
                continue

            stored_start = data.get("startTime")
            if stored_start is not None:
                info = read_proc_info(pid)
                if info is not None and info[3] != stored_start:
                    _unlink_session_files(p, pid)
                    continue

            total += 1
            if st == "waiting":
                waiting += 1
            elif st == "working":
                working += 1
    except Exception:
        return None

    return (waiting, working, total) if total > 0 else None


def abbrev_path(path: str, max_len: int = 16) -> str:
    home = str(Path.home())
    if path == home:
        p = "~"
    elif path.startswith(home + "/"):
        p = "~" + path[len(home) :]
    else:
        p = path
    if len(p) <= max_len:
        return p
    parts = [x for x in p.split("/") if x]
    if len(parts) <= 1:
        return "…" + p[-(max_len - 1) :]
    prefix = "~/" if p.startswith("~/") else "/"
    if p.startswith("~/"):
        parts = parts[1:]
    # Abbreviate parent dirs to first char
    short_parents = [part[0] for part in parts[:-1]]
    candidate = prefix + "/".join(short_parents + [parts[-1]])
    if len(candidate) <= max_len:
        return candidate
    tail = parts[-1]
    if len(tail) >= max_len:
        return "…" + tail[-(max_len - 1) :]
    return "…/" + tail


def get_git_segment(cwd: str) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", cwd, "status", "--porcelain=v1", "-b"],
            capture_output=True,
            text=True,
            timeout=0.3,
        )
        if proc.returncode != 0:
            return ""
        lines = proc.stdout.splitlines()
        if not lines:
            return ""
        head = lines[0]
        branch = ""
        if head.startswith("## "):
            b = head[3:].split("...")[0].strip()
            if b.startswith("No commits yet on "):
                b = b[len("No commits yet on ") :]
            elif b.startswith("HEAD (no branch)"):
                b = "detached"
            branch = b
        staged = 0
        untracked = 0
        for ln in lines[1:]:
            if ln.startswith("??"):
                untracked += 1
            elif len(ln) >= 2 and ln[0] not in (" ", "?"):
                staged += 1
        parts = [f"{C_MAUVE}⎇ {branch}{RESET}"] if branch else []
        if staged:
            parts.append(f"{C_GREEN}+{staged}{RESET}")
        if untracked:
            parts.append(f"{C_PEACH}?{untracked}{RESET}")
        return " ".join(parts)
    except Exception:
        return ""


def format_tokens(n: int) -> str:
    if n >= 1_000_000:
        # Handle 1048576 (1MiB) as 1M, 2097152 as 2M, etc.
        val = round(n / 1_000_000, 1)
        if abs(val - round(val)) < 0.06:
            return f"{int(round(val))}M"
        return f"{val:.1f}M"
    if n >= 1_000:
        return f"{round(n / 1_000)}k"
    return str(n)


def build_context_bar(ctx: dict[str, Any] | None, bar_len: int = 15) -> str:
    if not ctx:
        return ""
    pct = ctx.get("used_percentage")
    size = ctx.get("context_window_size") or 0
    if pct is None and size:
        used = (ctx.get("total_input_tokens") or 0) + (ctx.get("total_output_tokens") or 0)
        pct = round((used / size) * 100) if size > 0 else 0
    if pct is None:
        return ""
    pct_int = max(0, min(100, int(round(float(pct)))))
    if pct_int >= 80:
        color = C_RED
    elif pct_int >= 55:
        color = C_PEACH
    else:
        color = C_PINK

    bar_len = max(7, bar_len)
    if bar_len % 2 == 0:
        bar_len += 1
    mid = bar_len // 2
    filled = max(0, min(bar_len, round((pct_int / 100) * bar_len)))
    chars = []
    for i in range(bar_len):
        if i == mid:
            chars.append(f"{C_MUTED}|{RESET}")
        elif i < filled:
            chars.append(f"{color}─{RESET}")
        else:
            chars.append(f"{C_BAR_EMPTY}─{RESET}")
    bar = "".join(chars)
    max_str = format_tokens(int(size)) if size else ""
    if max_str:
        return f"{C_BAR_EMPTY}─{RESET}{color}{pct_int}%{RESET}{bar}{C_MUTED}{max_str}{RESET}{C_BAR_EMPTY}─{RESET}"
    return f"{C_BAR_EMPTY}─{RESET}{color}{pct_int}%{RESET}{bar}"


def read_orchestrator_role(role: str, settings_path: Path | None = None) -> str:
    """Return the configured Orchestrator model string for a role ('' if unset)."""
    try:
        data = json.loads((settings_path or SETTINGS_PATH).read_text(encoding="utf-8"))
        return str((data.get("orchestrator") or {}).get(role) or "").strip()
    except Exception:
        return ""


def read_orchestrator_planner(settings_path: Path | None = None) -> str:
    """Return the configured Orchestrator planner model string ('' if unset)."""
    return read_orchestrator_role("planner", settings_path)


_VENDOR_PREFIX_RE = re.compile(r"^(claude|gemini(?:[\s-]+[\d.]+)?|gpt)[\s-]+", re.I)


def short_planner_label(planner: str) -> str:
    """'Claude Opus 5.5 (Medium)' -> 'Opus 5.5'; 'Gemini 4 Neon (XHigh)' -> 'Neon'."""
    s = _EFFORT_PAREN_RE.sub("", planner).strip()
    s = _EFFORT_SUFFIX_RE.sub("", s).strip()
    return _VENDOR_PREFIX_RE.sub("", s).strip()


def compact_model_label(model: str) -> str:
    """'Claude Opus 5.5 (Medium)' -> 'Opus'; 'Gemini 4 Hydrogen' -> 'Hydrogen'."""
    s = short_planner_label(model)
    return re.sub(r"[\s-]+[\d.]+$", "", s).strip()


def _extract_effort(model_str: str) -> str:
    """Extract normalized effort level from a model string, or '' if absent."""
    if not model_str:
        return ""
    m = _EFFORT_PAREN_RE.search(model_str) or _EFFORT_SUFFIX_RE.search(model_str)
    return m.group(1).lower() if m else ""


def read_orchestrator_effort(model_name: str, settings_path: Path | None = None) -> str:
    """Return configured Planner effort for Orchestrator from agy settings (default 'high')."""
    return _extract_effort(read_orchestrator_planner(settings_path)) or "high"


def read_session_effort(
    agy_pid: int,
    agy_start: int | None,
    effort_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Read optional per-PID Orchestrator effort override from `<effort_dir>/<agy_pid>.json`."""
    if agy_pid <= 1:
        return None
    path = (effort_dir or EFFORT_DIR) / f"{agy_pid}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("pid") != agy_pid:
        return None
    stored_start = data.get("startTime")
    if stored_start is not None and agy_start is not None and stored_start != agy_start:
        return None
    return data


def format_model(
    model: dict[str, Any] | None,
    *,
    settings_path: Path | None = None,
    agy_pid: int | None = None,
    agy_start: int | None = None,
    effort_dir: Path | None = None,
) -> str:
    if not model:
        return ""
    name = str(model.get("display_name") or model.get("id") or "")
    effort = str(model.get("effort") or "").lower()
    if name.lower().startswith("orchestrator"):
        override = (
            read_session_effort(agy_pid, agy_start, effort_dir=effort_dir)
            if agy_pid is not None
            else None
        )
        planner = (
            str((override or {}).get("planner") or "").strip()
            or read_orchestrator_role("planner", settings_path)
        )
        executor = (
            str((override or {}).get("executor") or "").strip()
            or read_orchestrator_role("executor", settings_path)
        )
        labels = [x for x in (compact_model_label(m) for m in (planner, executor) if m) if x]
        if labels:
            name = f"Orchestrator ({'/'.join(labels)})"
        if not effort:
            planner_effort = (
                str((override or {}).get("plannerEffort") or "").strip().lower()
                or _extract_effort(planner)
            )
            executor_effort = (
                str((override or {}).get("executorEffort") or "").strip().lower()
                or _extract_effort(executor)
            )
            if (planner or planner_effort) and (executor or executor_effort):
                effort = f"{planner_effort or 'high'}/{executor_effort or 'medium'}"
            elif planner or planner_effort:
                effort = planner_effort or "high"
            elif executor or executor_effort:
                effort = executor_effort or "medium"
            else:
                effort = read_orchestrator_effort(name, settings_path=settings_path)
    if effort:
        name = re.sub(r"\s*\((none|minimal|low|medium|high|xhigh|max)\)\s*$", "", name, flags=re.I)
        return f"{C_PINK}{name}{RESET} {C_MAUVE}({effort}){RESET}"
    return f"{C_PINK}{name}{RESET}"


def _sanitize_badge_text(text: str) -> str:
    """Strip ANSI/control sequences and cap badge label length for safe statusline rendering."""
    cleaned = ANSI_RE.sub("", text)
    cleaned = cleaned.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    cleaned = _CONTROL_CHAR_RE.sub("", cleaned)
    cleaned = " ".join(cleaned.split()).strip()
    if len(cleaned) > _BADGE_MAX_LEN:
        cleaned = cleaned[: _BADGE_MAX_LEN - 1].rstrip() + "…"
    return cleaned


def read_session_badges(
    agy_pid: int,
    agy_start: int | None,
    badges_dir: Path | None = None,
) -> list[str]:
    """Read optional per-PID status badges from `<badges_dir>/<agy_pid>/*.json`."""
    pid_dir = (badges_dir or BADGES_DIR) / str(agy_pid)
    try:
        if not pid_dir.is_dir():
            return []
        files = sorted(pid_dir.glob("*.json"), key=lambda p: p.name)
    except Exception:
        return []

    entries: list[tuple[int, str, str]] = []
    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        if data.get("pid") != agy_pid:
            continue
        stored_start = data.get("startTime")
        if stored_start is not None and agy_start is not None and stored_start != agy_start:
            continue
        raw_text = data.get("text")
        if not isinstance(raw_text, str):
            continue
        clean_text = _sanitize_badge_text(raw_text)
        if not clean_text:
            continue
        raw_order = data.get("order", 100)
        order = raw_order if isinstance(raw_order, int) and not isinstance(raw_order, bool) else 100
        color_name = str(data.get("color") or "mauve").lower()
        color = _BADGE_COLORS.get(color_name, C_MAUVE)
        entries.append((order, path.name, f"{color}{clean_text}{RESET}"))

    entries.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in entries]


_SESSION_PINS_MOD: Any | None = None
_SESSION_PINS_LOADED = False


def _load_session_pins() -> Any | None:
    global _SESSION_PINS_MOD, _SESSION_PINS_LOADED
    if _SESSION_PINS_LOADED:
        return _SESSION_PINS_MOD
    _SESSION_PINS_LOADED = True
    mod_path = Path(__file__).resolve().parent / "session_pins.py"
    if not mod_path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location("hyperagy_session_pins", mod_path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _SESSION_PINS_MOD = mod
        return mod
    except Exception:
        return None


def is_conversation_pinned(conv_id: str, pins_path: Path | None = None) -> bool:
    cid = conv_id.strip()
    if not cid:
        return False
    mod = _load_session_pins()
    if mod is None:
        return False
    try:
        return bool(mod.is_pinned(cid, pins_path=pins_path))
    except Exception:
        return False


def format_left_status(
    title: str,
    tail_left_str: str,
    widget_str: str,
    width: int,
    *,
    pinned: bool = False,
) -> str:
    """Format line 1's left section with optional pin badge and truncated title."""
    pin_prefix = f"{C_ACCENT}📌{RESET} " if pinned else ""
    pin_w = visible_len(pin_prefix)
    if title:
        avail_for_title = max(
            8, width - visible_len(widget_str) - visible_len(tail_left_str) - pin_w - 8
        )
        max_title = min(36, avail_for_title)
        short_title = (
            title if len(title) <= max_title else title[: max(1, max_title - 1)] + "…"
        )
        return f"{pin_prefix}{C_ROSE}✦ {short_title}{RESET} {C_MUTED}>{RESET} {tail_left_str}"
    return f"{pin_prefix}{tail_left_str}" if pinned else tail_left_str


def main() -> None:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        payload = {}

    bridge_counts = sync_session_bridge(payload)
    agy_proc: tuple[int, int | None] | None = find_agy_process()
    if agy_proc is None:
        kitty = capture_kitty_env()
        if kitty:
            agy_proc = find_existing_bridge_for_window(kitty[1], kitty[0])

    width = max(40, int(payload.get("terminal_width") or 100) - 2)
    cwd = payload.get("cwd") or (payload.get("workspace") or {}).get("current_dir") or os.getcwd()

    # Line 1 right: session-bridge ("1 waiting · 0/6" or "0/6")
    widget_str = ""
    if bridge_counts:
        w, wk, tot = bridge_counts
        segs: list[str] = []
        if w > 0:
            segs.append(f"{C_ACCENT}{BOLD}{w} waiting{RESET}")
        segs.append(f"{C_TEXT}{wk}/{tot}{RESET}")
        widget_str = f" {C_MUTED}·{RESET} ".join(segs)

    # Line 1 left: session_name > path  git  subagents  badges
    tail_left: list[str] = [f"{C_BLUE}📁 {abbrev_path(cwd, 16)}{RESET}"]
    vcs = payload.get("vcs") or {}
    if vcs.get("type") == "git" or (Path(cwd) / ".git").exists():
        git_seg = get_git_segment(cwd)
        if git_seg:
            tail_left.append(git_seg)

    subagents = payload.get("subagents") or []
    running_subs = sum(1 for s in subagents if s.get("status") in ("running", "waiting"))
    if running_subs:
        tail_left.append(f"{C_PEACH}⚡{running_subs}{RESET}")

    if agy_proc is not None:
        tail_left.extend(read_session_badges(agy_proc[0], agy_proc[1]))

    tail_left_str = " ".join(tail_left)

    title = (payload.get("conversation_title") or "").strip()
    conv_id = str(payload.get("conversation_id") or payload.get("session_id") or "").strip()
    pinned = is_conversation_pinned(conv_id)
    left_str = format_left_status(
        title, tail_left_str, widget_str, width, pinned=pinned
    )

    if widget_str:
        gap1 = width - visible_len(left_str) - visible_len(widget_str)
        line1 = f"{left_str}{' ' * gap1}{widget_str}" if gap1 >= 2 else f"{left_str}  {widget_str}"
    else:
        line1 = left_str

    # Top line: [mode] + full-width context bar + model (with vim mode on left if active)
    vim = payload.get("vim") or {}
    vim_mode = vim.get("mode")
    vim_str = f"{C_ROSE}-- {vim_mode} --{RESET}" if (vim_mode and vim_mode != "NORMAL") else ""

    mode = payload.get("cycle_mode") or "default"
    mode_str = f"{C_MAUVE}[{mode}]{RESET}"

    prefix_parts = [p for p in (vim_str, mode_str) if p]
    prefix_str = " ".join(prefix_parts)

    model_seg = format_model(
        payload.get("model"),
        agy_pid=agy_proc[0] if agy_proc is not None else None,
        agy_start=agy_proc[1] if agy_proc is not None else None,
    )
    ctx = payload.get("context_window")

    # Compute exact bar length so the gap before model_seg is always 2 spaces
    ctx_pct_len = len(f"{int(round(float(ctx.get('used_percentage') or 0)))}%") if ctx else 0
    ctx_max_len = len(format_tokens(int(ctx.get("context_window_size") or 0))) if (ctx and ctx.get("context_window_size")) else 0
    ctx_fixed = 1 + ctx_pct_len + ctx_max_len + (1 if ctx_max_len else 0)
    prefix_w = visible_len(prefix_str) + 2 if prefix_str else 0
    model_w = visible_len(model_seg) + 2 if model_seg else 0
    raw_bar = max(7, width - prefix_w - model_w - ctx_fixed)
    # build_context_bar keeps bar_len odd; round down to odd so it never overflows
    bar_len = raw_bar if raw_bar % 2 == 1 else max(7, raw_bar - 1)
    ctx_bar = build_context_bar(ctx, bar_len=bar_len)

    if prefix_str and ctx_bar and model_seg:
        gap2 = width - visible_len(prefix_str) - 2 - visible_len(ctx_bar) - visible_len(model_seg)
        mid_gap = " " * max(2, gap2)
        line2 = f"{prefix_str}  {ctx_bar}{mid_gap}{model_seg}"
    elif ctx_bar and model_seg:
        gap2 = width - visible_len(ctx_bar) - visible_len(model_seg)
        line2 = f"{ctx_bar}{' ' * gap2}{model_seg}" if gap2 >= 2 else f"{ctx_bar}  {model_seg}"
    else:
        line2 = "  ".join(p for p in (prefix_str, ctx_bar, model_seg) if p)

    lines = [p for p in (line2, line1) if p]

    # When running inside a CAO-managed terminal, emit the native agy footer hint
    # so cli-agent-orchestrator's antigravity_cli provider can track IDLE/PROCESSING.
    if os.environ.get("CAO_TERMINAL_ID"):
        agent_state = str(payload.get("agent_state") or "idle")
        if payload.get("tool_confirmation_pending") or agent_state == "reviewing":
            pass
        elif agent_state in ("working", "tool_use", "thinking", "planning"):
            lines.append(f"{C_MUTED}esc to cancel{RESET}")
        else:
            lines.append(f"{C_MUTED}? for shortcuts{RESET}")

    sys.stdout.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
