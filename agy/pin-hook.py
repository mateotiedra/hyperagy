#!/usr/bin/env python3
"""
Antigravity PreInvocation hook for instant /pin and /unpin slash commands.

Intercepts `/pin [session id]` and `/unpin [session id]` (either raw or expanded
via the pin/unpin SKILL.md sentinel) at invocationNum == 0, updates
~/.gemini/antigravity-cli/session-pins.json, syncs ConversationService when
available, nudges agy's statusline, and terminates the turn with inline
user_markdown feedback (0 LLM tokens).
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable

_DIRECT_CMD_RE = re.compile(r"^\s*/(pin|unpin)(?:\s+(\S+))?\s*$", re.I)
_SENTINEL_RE = re.compile(r"<!--\s*hyperagy:cmd=(pin|unpin)\s*-->", re.I)
_ARGS_LINE_RE = re.compile(
    r"^\s*(?:user\s+arguments|arguments|args)\s*:\s*(.*)$", re.I
)
_SKILL_BOILERPLATE_END = "Then report "


def _load_session_pins() -> Any:
    mod_path = Path(__file__).resolve().parent / "session_pins.py"
    spec = importlib.util.spec_from_file_location("hyperagy_session_pins", mod_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load {mod_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_PINS = _load_session_pins()


def parse_pin_command(last_user_input: str) -> tuple[str, str] | None:
    """Parse `/pin [id]`, `/unpin [id]`, or an expanded pin/unpin skill prompt."""
    if not isinstance(last_user_input, str) or not last_user_input.strip():
        return None

    direct = _DIRECT_CMD_RE.match(last_user_input)
    if direct:
        cmd = direct.group(1).lower()
        arg = (direct.group(2) or "").strip()
        return cmd, arg

    sentinel = _SENTINEL_RE.search(last_user_input)
    if not sentinel:
        return None

    cmd = sentinel.group(1).lower()
    after = last_user_input[sentinel.end() :]
    lines = after.splitlines()

    for line in lines:
        m = _ARGS_LINE_RE.match(line)
        if m:
            raw_args = m.group(1).strip()
            if raw_args:
                return cmd, raw_args.split()[0]

    for idx, line in enumerate(lines):
        if line.strip().startswith(_SKILL_BOILERPLATE_END):
            for tail in lines[idx + 1 :]:
                stripped = tail.strip()
                if stripped and not stripped.startswith("```"):
                    return cmd, stripped.split()[0]
            break

    return cmd, ""


def _terminate_with_markdown(message: str) -> dict[str, Any]:
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": "",
                    "metadata": {"user_markdown": message},
                }
            }
        ],
        "terminationBehavior": "terminate",
    }


def _default_nudge() -> None:
    proc = _PINS.find_agy_process()
    if proc is None:
        wid = os.environ.get("KITTY_WINDOW_ID")
        sock = os.environ.get("KITTY_LISTEN_ON")
        if wid and sock:
            try:
                proc = _PINS.find_existing_bridge_for_window(sock, int(wid))
            except ValueError:
                proc = None
    if proc is not None:
        _PINS.nudge_agy_statusline(proc[0])


def evaluate_hook(
    payload: dict[str, Any],
    *,
    pins_path: Path | None = None,
    db_path: Path | None = None,
    sync_fn: Callable[[str, bool], bool] | None = None,
    nudge_fn: Callable[[], None] | None = None,
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    if int(payload.get("invocationNum") or 0) != 0:
        return {}

    parsed = parse_pin_command(str(payload.get("lastUserInput") or ""))
    if parsed is None:
        return {}

    cmd, arg = parsed
    current_conv_id = str(payload.get("conversationId") or "").strip()

    if arg:
        target_id, err = _PINS.resolve_conversation_id(
            arg, db_path=db_path, pins_path=pins_path
        )
        if err or not target_id:
            return _terminate_with_markdown(err or f'Session "{arg}" not found.')
    else:
        if not current_conv_id:
            return _terminate_with_markdown("Cannot pin: no active conversation ID.")
        target_id = current_conv_id

    is_other = bool(arg and target_id != current_conv_id)
    short_label = f"`{target_id[:8]}` " if is_other else ""
    do_sync = sync_fn if sync_fn is not None else _PINS.sync_agy_annotation_pin
    do_nudge = nudge_fn if nudge_fn is not None else _default_nudge

    if cmd == "pin":
        now_pinned = _PINS.toggle_pin(target_id, pins_path=pins_path)
        try:
            do_sync(target_id, now_pinned)
        except Exception:
            pass
        try:
            do_nudge()
        except Exception:
            pass
        if now_pinned:
            return _terminate_with_markdown(
                f"📌 Session {short_label}pinned to the top of the resume list."
            )
        return _terminate_with_markdown(f"Session {short_label}unpinned.")

    was_pinned = _PINS.unpin(target_id, pins_path=pins_path)
    if was_pinned:
        try:
            do_sync(target_id, False)
        except Exception:
            pass
        try:
            do_nudge()
        except Exception:
            pass
        return _terminate_with_markdown(f"Session {short_label}unpinned.")
    return _terminate_with_markdown(f"Session {short_label}is not pinned.")


def main() -> None:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        result = evaluate_hook(payload)
    except Exception:
        result = {}
    sys.stdout.write(json.dumps(result) + "\n")


if __name__ == "__main__":
    main()
