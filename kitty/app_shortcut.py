"""Conditional per-app key injection kitten for Kitty.

Usage in kitty.conf:
    map <key> kitten app_shortcut.py <apps> <fallback_key> <mode> [payload...]

Arguments:
    apps          Comma-separated foreground executable names (e.g. `agy`, `agy,omp`).
    fallback_key  Key to forward when none of `apps` is in the foreground (e.g. `ctrl+p`).
    mode          One of:
                    - `cmd`:              inject payload text followed by Enter
                    - `stash-cmd`:        stash existing agy prompt text, clear it, run payload + Enter,
                                          and restore the stashed text once the prompt box returns
                    - `agy-mode`:         switch agy to payload mode (e.g. `plan`) via shift+tab steps,
                                          or toggle back to the previous mode if already active
                    - `agy-cycle-effort`: cycle agy's thinking/effort level via `/effort <next>`
                                          (stashing and restoring any draft prompt text)
                    - `text`:             inject payload text without Enter
                    - `key`:              send one or more key chords via send_key
    payload       Text, mode name, or key chords (multiple args joined with spaces for cmd/text).

Examples:
    map alt+m     kitten app_shortcut.py agy alt+m     stash-cmd /model
    map ctrl+p    kitten app_shortcut.py agy ctrl+p    agy-mode plan
    map shift+tab kitten app_shortcut.py agy shift+tab agy-cycle-effort
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import time
from typing import Any

from kittens.tui.handler import result_handler

_POLL_INTERVAL_S = 0.06
_INSTANT_CMD_GRACE_S = 0.45
_MAX_WATCH_S = 300.0
_MAX_CLEAR_ATTEMPTS = 3

_MODE_POLL_INTERVAL_S = 0.08
_MODE_STEP_WAIT_S = 0.35
_MODE_MAX_STEPS = 5

_EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max")
_EFFORT_OPTIMISTIC_TTL_S = 2.0

_CUSTOM_MODE_RE = re.compile(r"\[(default|accept-edits|auto|plan)\]")
_BUILTIN_MODE_RE = re.compile(r"(?:^|\s)(accept-edits|auto|plan)\s*·")
_CUSTOM_MODEL_EFFORT_RE = re.compile(
    r"([A-Za-z0-9][A-Za-z0-9 ._-]*?)\s*\((none|minimal|low|medium|high|xhigh|max)\)\s*$",
    re.I,
)
_BUILTIN_MODEL_EFFORT_RE = re.compile(
    r"(?:·|^)\s*([A-Za-z0-9][A-Za-z0-9 ._-]*?)\s*·\s*(none|minimal|low|medium|high|xhigh|max)\s*$",
    re.I,
)


def main(args: list[str]) -> str:
    return ""


def _matches_foreground_app(window: Any, apps: set[str]) -> bool:
    for proc in window.child.foreground_processes:
        cmdline = proc.get("cmdline") or []
        if cmdline and os.path.basename(cmdline[0]) in apps:
            return True
    return False


def _is_top_divider(line: str) -> bool:
    return len(line) >= 10 and set(line) == {"─"}


def _is_bottom_divider(line: str) -> bool:
    return len(line) >= 10 and line.startswith("────") and line.endswith("──")


def _find_prompt_bounds(lines: list[str]) -> tuple[int, int]:
    """Return (top_idx, bottom_idx) of agy's prompt box, or (-1, -1)."""
    last_non_empty = len(lines) - 1
    while last_non_empty >= 0 and not lines[last_non_empty].strip():
        last_non_empty -= 1
    if last_non_empty < 2:
        return -1, -1

    search_floor = max(0, last_non_empty - 24)
    bottom_idx = -1
    for i in range(last_non_empty, search_floor - 1, -1):
        if _is_bottom_divider(lines[i].rstrip()):
            bottom_idx = i
            break
    if bottom_idx < 2:
        return -1, -1

    top_idx = -1
    for i in range(bottom_idx - 1, max(-1, bottom_idx - 30), -1):
        if _is_top_divider(lines[i].rstrip()):
            top_idx = i
            break
    if top_idx < 0 or bottom_idx - top_idx < 2:
        return -1, -1

    return top_idx, bottom_idx


def _parse_agy_prompt(
    screen_text: str, ansi_text: str | None = None
) -> tuple[bool, str, int]:
    """Parse agy's prompt box from screen text.

    Returns (prompt_visible, draft_text, line_count).
    """
    lines = screen_text.splitlines()
    top_idx, bottom_idx = _find_prompt_bounds(lines)
    if top_idx < 0:
        return False, "", 0

    prompt_lines = lines[top_idx + 1 : bottom_idx]
    first_raw = prompt_lines[0].rstrip()
    if not first_raw.startswith(">"):
        return False, "", 0

    # Ignore dim/gray placeholder text if agy renders one on an empty single-line prompt.
    if ansi_text is not None and len(prompt_lines) == 1:
        ansi_lines = ansi_text.splitlines()
        if top_idx + 1 < len(ansi_lines):
            ansi_first = ansi_lines[top_idx + 1]
            after_prompt = ansi_first.split(">", 1)[-1]
            if re.match(
                r"^(?:\x1b\[[0-9;:]*m)*\s*\x1b\[(?:[0-9;:]*;)?(?:2|90)(?:;[0-9;:]*)?m",
                after_prompt,
            ):
                return True, "", 1

    extracted: list[str] = []
    first_body = first_raw[2:] if first_raw.startswith("> ") else first_raw[1:]
    extracted.append(first_body)

    for line in prompt_lines[1:]:
        stripped = line.rstrip()
        if stripped.startswith("  "):
            extracted.append(stripped[2:])
        else:
            extracted.append(stripped)

    text = "\n".join(extracted)
    if not text.strip():
        return True, "", len(prompt_lines)
    return True, text, len(prompt_lines)


def _parse_agy_status(screen_text: str) -> dict[str, str]:
    """Parse mode, model, and effort from agy's status lines below the prompt box."""
    lines = screen_text.splitlines()
    top_idx, bottom_idx = _find_prompt_bounds(lines)
    if top_idx < 0:
        return {}

    status_lines = [ln.rstrip() for ln in lines[bottom_idx + 1 :] if ln.strip()]
    info: dict[str, str] = {}

    for ln in status_lines:
        if "mode" not in info:
            m = _CUSTOM_MODE_RE.search(ln)
            if m:
                info["mode"] = m.group(1).lower()
            else:
                mb = _BUILTIN_MODE_RE.search(ln)
                if mb:
                    info["mode"] = mb.group(1).lower()

        if "effort" not in info:
            em = _CUSTOM_MODEL_EFFORT_RE.search(ln)
            if em:
                info["model"] = em.group(1).strip()
                info["effort"] = em.group(2).lower()
            else:
                eb = _BUILTIN_MODEL_EFFORT_RE.search(ln)
                if eb:
                    info["model"] = eb.group(1).strip()
                    info["effort"] = eb.group(2).lower()

    # Built-in status line omits mode name when in default mode.
    if "mode" not in info and "effort" in info:
        info["mode"] = "default"

    return info


def _effort_levels_for_model(model_name: str, current_effort: str) -> list[str]:
    lower = model_name.lower()
    if any(tok in lower for tok in ("neon", "hydrogen")):
        levels = ["low", "medium", "high", "xhigh"]
    else:
        levels = ["low", "medium", "high"]

    cur = current_effort.lower()
    if cur in _EFFORT_ORDER and cur not in levels:
        levels.append(cur)
        levels.sort(key=lambda lv: _EFFORT_ORDER.index(lv))
    return levels


def _next_effort(model_name: str, current_effort: str) -> str:
    levels = _effort_levels_for_model(model_name, current_effort)
    cur = current_effort.lower()
    if cur in levels:
        return levels[(levels.index(cur) + 1) % len(levels)]
    return levels[0]


def _default_agent_mode() -> str:
    try:
        settings_path = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
        data = json.loads(settings_path.read_text(encoding="utf-8"))
        mode = str(data.get("agentMode") or "").strip().lower()
        if mode in ("accept-edits", "auto", "default"):
            return mode
    except Exception:
        pass
    return "default"


def _read_agy_prompt(window: Any) -> tuple[bool, str, int]:
    return _parse_agy_prompt(window.as_text(), window.as_text(as_ansi=True))


def _clear_prompt(window: Any, text: str, line_count: int) -> None:
    for _ in range(line_count + 1):
        window.send_key("down")
    window.send_key("ctrl+e")
    delete_count = len(text) + line_count + 4
    window.write_to_child(b"\x7f" * delete_count)


def _boss_store(boss: Any, attr: str) -> dict[Any, Any]:
    store = getattr(boss, attr, None)
    if store is None:
        store = {}
        setattr(boss, attr, store)
    return store


def _cancel_stash(boss: Any, window_id: int) -> str:
    """Cancel any active stash watcher and return its pending draft (if any)."""
    from kitty.fast_data_types import remove_timer

    stashes = _boss_store(boss, "_app_shortcut_stashes")
    entry = stashes.pop(window_id, None)
    if entry is None:
        return ""
    timer_id, pending_draft = entry
    if timer_id is not None:
        remove_timer(timer_id)
    return pending_draft


def _cancel_mode_timer(boss: Any, window_id: int) -> None:
    from kitty.fast_data_types import remove_timer

    timers = _boss_store(boss, "_app_shortcut_mode_timers")
    timer_id = timers.pop(window_id, None)
    if timer_id is not None:
        remove_timer(timer_id)


def _run_stash_cmd(
    boss: Any, window: Any, apps: set[str], fallback_key: str, cmd_text: str
) -> None:
    from kitty.fast_data_types import add_timer

    visible, draft, line_count = _read_agy_prompt(window)
    if not visible:
        window.send_key(fallback_key)
        return

    window_id = window.id
    inherited_draft = _cancel_stash(boss, window_id)
    effective_draft = draft or inherited_draft

    if not effective_draft:
        window.write_to_child(cmd_text)
        window.send_key("enter")
        return

    if draft:
        _clear_prompt(window, draft, line_count)
        initial_phase = "clearing"
        cmd_sent_at = 0.0
    else:
        # Prompt is already empty from an in-flight stash; inject immediately and preserve draft.
        window.write_to_child(cmd_text)
        window.send_key("enter")
        initial_phase = "waiting_overlay"
        cmd_sent_at = time.monotonic()

    state: dict[str, Any] = {
        "phase": initial_phase,
        "clear_attempts": 1 if draft else 0,
        "started_at": time.monotonic(),
        "cmd_sent_at": cmd_sent_at,
    }

    def on_tick(timer_id: int | None) -> None:
        w = boss.window_id_map.get(window_id)
        now = time.monotonic()
        if (
            w is None
            or w.destroyed
            or not _matches_foreground_app(w, apps)
            or now - state["started_at"] > _MAX_WATCH_S
        ):
            _cancel_stash(boss, window_id)
            return

        vis, cur_text, cur_lines = _read_agy_prompt(w)
        phase = state["phase"]

        if phase == "clearing":
            if vis and not cur_text:
                w.write_to_child(cmd_text)
                w.send_key("enter")
                state["phase"] = "waiting_overlay"
                state["cmd_sent_at"] = now
            elif vis and state["clear_attempts"] < _MAX_CLEAR_ATTEMPTS:
                state["clear_attempts"] += 1
                _clear_prompt(w, cur_text, cur_lines)
            else:
                _cancel_stash(boss, window_id)
            return

        if phase == "waiting_overlay":
            if not vis:
                state["phase"] = "waiting_return"
            elif now - state["cmd_sent_at"] >= _INSTANT_CMD_GRACE_S and not cur_text:
                w.paste_text(effective_draft)
                _cancel_stash(boss, window_id)
            return

        if phase == "waiting_return":
            if vis:
                if not cur_text:
                    w.paste_text(effective_draft)
                _cancel_stash(boss, window_id)

    timer_id = add_timer(on_tick, _POLL_INTERVAL_S, True)
    _boss_store(boss, "_app_shortcut_stashes")[window_id] = (timer_id, effective_draft)


def _run_agy_mode(
    boss: Any, window: Any, apps: set[str], fallback_key: str, target_mode: str
) -> None:
    from kitty.fast_data_types import add_timer

    screen_text = window.as_text()
    visible, _, _ = _parse_agy_prompt(screen_text)
    if not visible:
        window.send_key(fallback_key)
        return

    status = _parse_agy_status(screen_text)
    current_mode = status.get("mode")
    if not current_mode:
        window.send_key("shift+tab")
        return

    window_id = window.id
    _cancel_mode_timer(boss, window_id)
    prev_modes = _boss_store(boss, "_app_shortcut_prev_modes")

    target = target_mode.strip().lower()
    if current_mode == target:
        desired = prev_modes.get(window_id) or _default_agent_mode()
        if desired == target:
            desired = "default"
    else:
        prev_modes[window_id] = current_mode
        desired = target

    if current_mode == desired:
        return

    window.send_key("shift+tab")
    state: dict[str, Any] = {
        "last_mode": current_mode,
        "last_step_at": time.monotonic(),
        "steps": 1,
    }

    def on_tick(timer_id: int | None) -> None:
        w = boss.window_id_map.get(window_id)
        now = time.monotonic()
        if w is None or w.destroyed or not _matches_foreground_app(w, apps):
            _cancel_mode_timer(boss, window_id)
            return

        cur = _parse_agy_status(w.as_text()).get("mode")
        if cur == desired:
            _cancel_mode_timer(boss, window_id)
            return

        changed = cur is not None and cur != state["last_mode"]
        timed_out = now - state["last_step_at"] >= _MODE_STEP_WAIT_S
        if not changed and not timed_out:
            return

        if state["steps"] >= _MODE_MAX_STEPS:
            _cancel_mode_timer(boss, window_id)
            return

        if cur is not None:
            state["last_mode"] = cur
        state["last_step_at"] = now
        state["steps"] += 1
        w.send_key("shift+tab")

    timer_id = add_timer(on_tick, _MODE_POLL_INTERVAL_S, True)
    _boss_store(boss, "_app_shortcut_mode_timers")[window_id] = timer_id


def _run_agy_cycle_effort(
    boss: Any, window: Any, apps: set[str], fallback_key: str
) -> None:
    screen_text = window.as_text()
    visible, _, _ = _parse_agy_prompt(screen_text)
    if not visible:
        window.send_key(fallback_key)
        return

    status = _parse_agy_status(screen_text)
    model_name = status.get("model", "")
    screen_effort = status.get("effort", "")
    if not screen_effort:
        # Model has fixed reasoning effort or status line wasn't readable; open /effort picker.
        _run_stash_cmd(boss, window, apps, fallback_key, "/effort")
        return

    window_id = window.id
    now = time.monotonic()
    optimistic = _boss_store(boss, "_app_shortcut_effort_cache")
    cached = optimistic.get(window_id)

    current_effort = screen_effort
    if cached is not None:
        cached_model, cached_effort, cached_at = cached
        if (
            cached_model == model_name
            and now - cached_at <= _EFFORT_OPTIMISTIC_TTL_S
        ):
            current_effort = cached_effort

    target_effort = _next_effort(model_name, current_effort)
    optimistic[window_id] = (model_name, target_effort, now)
    _run_stash_cmd(boss, window, apps, fallback_key, f"/effort {target_effort}")


@result_handler(no_ui=True)
def handle_result(
    args: list[str], answer: str, target_window_id: int, boss: Any
) -> None:
    # args: [kitten_name, apps, fallback_key, mode, *payload]
    if len(args) < 4:
        return

    window = boss.window_id_map.get(target_window_id)
    if window is None:
        return

    apps = {name.strip() for name in args[1].split(",") if name.strip()}
    fallback_key = args[2]
    mode = args[3]
    payload = args[4:]

    if not _matches_foreground_app(window, apps):
        window.send_key(fallback_key)
        return

    if mode == "cmd" and payload:
        window.write_to_child(" ".join(payload))
        window.send_key("enter")
    elif mode == "stash-cmd" and payload:
        _run_stash_cmd(boss, window, apps, fallback_key, " ".join(payload))
    elif mode == "agy-mode":
        target_mode = payload[0] if payload else "plan"
        _run_agy_mode(boss, window, apps, fallback_key, target_mode)
    elif mode == "agy-cycle-effort":
        _run_agy_cycle_effort(boss, window, apps, fallback_key)
    elif mode == "text" and payload:
        window.write_to_child(" ".join(payload))
    elif mode == "key" and payload:
        for key in payload:
            window.send_key(key)
