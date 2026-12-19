#!/usr/bin/env python3
"""
Lightweight supervisor CLI for hyperagy (Option B: tab switching + native /voice live).

Commands:
  status [--json]                  List live agy/omp sessions across Kitty instances
  focus <target> [--voice]         Focus target session's Kitty window (optionally send /voice live)
  launch <cwd> [--title <name>]    Launch a new agy session in a Kitty tab at <cwd>
  open <url>                       Open an http(s)/file URL in the default browser
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any
from urllib.parse import urlparse

SESSIONS_DIR = Path.home() / ".omp" / "agent" / "session-bridge"
AGY_PINS_FILE = Path.home() / ".gemini" / "antigravity-cli" / "session-pins.json"
OMP_PINS_FILE = Path.home() / ".omp" / "agent" / "session-pins.json"
STATE_ORDER = {"waiting": 0, "working": 1, "idle": 2}
STATE_ICON = {"waiting": "🔔", "working": "🚀", "idle": "💤"}
ALLOWED_URL_SCHEMES = {"http", "https", "file"}


def _read_proc_info(pid: int) -> tuple[str, str, int, int] | None:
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


def _is_pid_alive(pid: int, expected_start: int | None = None) -> bool:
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
    info = _read_proc_info(pid)
    if info is None:
        return True
    if info[1] in ("Z", "X"):
        return False
    if expected_start is not None and info[3] != expected_start:
        return False
    return True


def _read_pin_file(path: Path) -> set[str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return set()
    if not isinstance(data, list):
        return set()
    return {item.strip() for item in data if isinstance(item, str) and item.strip()}


def _load_pinned_ids() -> set[str]:
    agy_path = Path(os.environ.get("HYPERAGY_PINS_FILE") or AGY_PINS_FILE)
    omp_path = Path(os.environ.get("HYPERAGY_OMP_PINS_FILE") or OMP_PINS_FILE)
    return _read_pin_file(agy_path) | _read_pin_file(omp_path)


def _format_elapsed(iso_ts: Any) -> str:
    if not isinstance(iso_ts, str) or not iso_ts:
        return ""
    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        secs = max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
    except Exception:
        return ""
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m"
    return f"{secs // 3600}h{(secs % 3600) // 60:02d}m"


def _shorten_cwd(cwd: str) -> str:
    home = str(Path.home())
    if cwd == home:
        return "~"
    if cwd.startswith(home + "/"):
        return "~" + cwd[len(home) :]
    return cwd


def load_live_sessions(sessions_dir: Path | None = None) -> list[dict[str, Any]]:
    base = sessions_dir or Path(os.environ.get("HYPERAGY_SESSIONS_DIR") or SESSIONS_DIR)
    if not base.exists():
        return []
    pinned_ids = _load_pinned_ids()
    current_conv = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    entries: list[dict[str, Any]] = []

    for path in base.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        pid = data.get("pid")
        if not isinstance(pid, int):
            continue
        start_time = data.get("startTime") if isinstance(data.get("startTime"), int) else None
        if not _is_pid_alive(pid, start_time):
            continue

        conv_id = str(data.get("agyConversationId") or "")
        sess_id = str(data.get("sessionId") or "")
        pinned = (bool(conv_id) and conv_id in pinned_ids) or (bool(sess_id) and sess_id in pinned_ids)
        state = str(data.get("state") or "idle")
        if state not in STATE_ORDER:
            state = "idle"
        sock = str(data.get("kittySocketPath") or "")
        win_id = data.get("kittyWindowId")

        entries.append(
            {
                "pid": pid,
                "sessionId": sess_id,
                "conversationId": conv_id,
                "sessionName": str(data.get("sessionName") or f"pid-{pid}"),
                "conversationTitle": str(data.get("conversationTitle") or ""),
                "state": state,
                "pinned": pinned,
                "isSelf": bool(current_conv and conv_id == current_conv),
                "cwd": str(data.get("cwd") or ""),
                "shortCwd": _shorten_cwd(str(data.get("cwd") or "")),
                "kittyWindowId": win_id if isinstance(win_id, int) else None,
                "kittySocketPath": sock,
                "updatedAt": str(data.get("updatedAt") or ""),
                "waitingElapsed": _format_elapsed(data.get("waitingSince")) if state == "waiting" else "",
            }
        )

    entries.sort(
        key=lambda e: (
            0 if e["pinned"] else 1,
            STATE_ORDER.get(e["state"], 9),
            e["updatedAt"],
        )
    )
    return entries


def resolve_target(target: str, sessions: list[dict[str, Any]]) -> dict[str, Any] | None:
    needle = target.strip()
    if not needle:
        return None
    low = needle.lower()

    # Exact matches first: PID, sessionId, conversationId, kittyWindowId
    for entry in sessions:
        if (
            str(entry["pid"]) == needle
            or entry["sessionId"].lower() == low
            or entry["conversationId"].lower() == low
            or (entry["kittyWindowId"] is not None and f"win:{entry['kittyWindowId']}" == low)
        ):
            return entry

    # Prefix matches on IDs
    prefix_matches = [
        e
        for e in sessions
        if (e["sessionId"] and e["sessionId"].lower().startswith(low))
        or (e["conversationId"] and e["conversationId"].lower().startswith(low))
    ]
    if len(prefix_matches) == 1:
        return prefix_matches[0]

    # Substring match on title / sessionName / cwd
    sub_matches = [
        e
        for e in sessions
        if low in e["sessionName"].lower()
        or low in e["conversationTitle"].lower()
        or low in e["cwd"].lower()
    ]
    if len(sub_matches) == 1:
        return sub_matches[0]
    if len(sub_matches) > 1:
        raise SystemExit(
            f"Ambiguous target '{target}'. Matches: "
            + ", ".join(f"{m['sessionId'] or m['pid']} ({m['sessionName']})" for m in sub_matches)
        )
    return None


def _run_kitten(sock: str, *args: str) -> subprocess.CompletedProcess[str]:
    cmd = ["kitten", "@"]
    if sock:
        cmd.extend(["--to", sock])
    cmd.extend(args)
    return subprocess.run(cmd, capture_output=True, text=True)


def _pick_kitty_socket(sessions: list[dict[str, Any]]) -> str:
    env_sock = os.environ.get("KITTY_LISTEN_ON", "").strip()
    if env_sock:
        return env_sock
    for entry in sessions:
        sock = entry.get("kittySocketPath") or ""
        if sock:
            path = sock.removeprefix("unix:")
            if Path(path).exists():
                return sock
    for sock_path in sorted(Path("/tmp").glob("kitty-*")):
        if sock_path.is_socket():
            return f"unix:{sock_path}"
    raise SystemExit("No running Kitty remote-control socket found.")


def cmd_status(args: argparse.Namespace) -> int:
    sessions = load_live_sessions()
    if args.json:
        print(json.dumps(sessions, indent=2, ensure_ascii=False))
        return 0
    if not sessions:
        print("No active hyperagy sessions found.")
        return 0
    for e in sessions:
        icon = STATE_ICON.get(e["state"], "💤")
        pin = "📌 " if e["pinned"] else ""
        self_tag = " [self]" if e["isSelf"] else ""
        wait = f" ({e['waitingElapsed']})" if e["waitingElapsed"] else ""
        sid = e["sessionId"] or f"pid-{e['pid']}"
        win = f"win:{e['kittyWindowId']}" if e["kittyWindowId"] is not None else "no-win"
        print(f"{icon} {pin}{sid}  {e['state']}{wait}  {win}  {e['sessionName']}{self_tag}  — {e['shortCwd']}")
    return 0


def cmd_focus(args: argparse.Namespace) -> int:
    sessions = load_live_sessions()
    target = resolve_target(args.target, sessions)
    if target is None:
        raise SystemExit(f"No live session matched '{args.target}'.")
    sock = target["kittySocketPath"]
    win_id = target["kittyWindowId"]
    if not sock or win_id is None:
        raise SystemExit(f"Session '{target['sessionName']}' has no Kitty window metadata.")

    res = _run_kitten(sock, "focus-window", "--match", f"id:{win_id}")
    if res.returncode != 0:
        raise SystemExit(f"Failed to focus Kitty window {win_id}: {res.stderr.strip()}")

    if args.voice:
        time.sleep(0.15)
        send_res = _run_kitten(sock, "send-text", "--match", f"id:{win_id}", "/voice live\r")
        if send_res.returncode != 0:
            raise SystemExit(
                f"Focused window {win_id}, but failed to trigger /voice live: {send_res.stderr.strip()}"
            )
        print(f"Focused '{target['sessionName']}' (win:{win_id}) and sent /voice live.")
    else:
        print(f"Focused '{target['sessionName']}' (win:{win_id}).")
    return 0


def cmd_launch(args: argparse.Namespace) -> int:
    cwd = Path(args.cwd).expanduser().resolve()
    if not cwd.is_dir():
        raise SystemExit(f"Directory does not exist: {cwd}")
    sessions = load_live_sessions()
    sock = _pick_kitty_socket(sessions)

    kitten_args = ["launch", "--type=tab", "--cwd", str(cwd)]
    if args.title:
        kitten_args.extend(["--tab-title", args.title])
    kitten_args.append("agy")

    res = _run_kitten(sock, *kitten_args)
    if res.returncode != 0:
        raise SystemExit(f"Failed to launch agy tab in {cwd}: {res.stderr.strip()}")
    win_id = res.stdout.strip()
    print(f"Launched agy in new Kitty tab ({win_id or 'ok'}) at {cwd}.")
    return 0


def cmd_open(args: argparse.Namespace) -> int:
    url = args.url.strip()
    parsed = urlparse(url)
    if parsed.scheme not in ALLOWED_URL_SCHEMES:
        raise SystemExit(f"Unsupported URL scheme '{parsed.scheme}'. Allowed: http, https, file.")
    res = subprocess.run(["xdg-open", url], capture_output=True, text=True)
    if res.returncode != 0:
        raise SystemExit(f"Failed to open URL: {res.stderr.strip()}")
    print(f"Opened {url}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="hyperagy supervisor CLI (Option B)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="List live agy/omp sessions")
    p_status.add_argument("--json", action="store_true", help="Emit JSON output")
    p_status.set_defaults(func=cmd_status)

    p_focus = sub.add_parser("focus", help="Focus a live session's Kitty window")
    p_focus.add_argument("target", help="PID, session ID/prefix, title, or cwd substring")
    p_focus.add_argument("--voice", action="store_true", help="Also send '/voice live' to the focused session")
    p_focus.set_defaults(func=cmd_focus)

    p_launch = sub.add_parser("launch", help="Launch agy in a new Kitty tab")
    p_launch.add_argument("cwd", help="Working directory for the new session")
    p_launch.add_argument("--title", default="", help="Optional Kitty tab title")
    p_launch.set_defaults(func=cmd_launch)

    p_open = sub.add_parser("open", help="Open an http(s)/file URL in the default browser")
    p_open.add_argument("url", help="URL to open")
    p_open.set_defaults(func=cmd_open)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
