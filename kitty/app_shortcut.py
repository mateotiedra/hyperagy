"""Conditional per-app key injection kitten for Kitty.

Usage in kitty.conf:
    map <key> kitten app_shortcut.py <apps> <fallback_key> <mode> [payload...]

Arguments:
    apps          Comma-separated foreground executable names (e.g. `agy`, `agy,copilot`).
    fallback_key  Key to forward when none of `apps` is in the foreground (e.g. `ctrl+p`).
    mode          One of:
                    - `cmd`:              inject payload text followed by Enter
                    - `stash-cmd`:        stash existing agy prompt text, clear it, run payload + Enter,
                                          and restore the stashed text once the prompt box returns
                    - `prepend-cmd`:      if prompt has draft text, prepend `<payload> ` to it and
                                          submit; if prompt is empty, run payload + Enter directly
                    - `agy-mode`:         switch agy to payload mode (e.g. `plan`) via shift+tab steps,
                                          or toggle back to the previous mode if already active
                    - `agy-cycle-effort`: cycle agy's thinking/effort level via `/effort <next>`
                                          (stashing and restoring any draft prompt text)
                    - `agy-cycle-model`:  cycle agy's active model through a `|`-separated list
                                          via `/model` picker search (stashing & restoring draft)
                    - `agy-send-with-model`: switch agy to `<model>|<effort>|<message>` (skipping
                                          `/model` or `/effort` if already active) and send `<message>`
                    - `agy-stash`:        toggle-stash the current agy prompt draft (stash & clear,
                                          unstash on next press, or swap if both are non-empty)
                    - `agy-worktree`:     open the Kitty Git worktree picker overlay to switch or
                                          launch agy in a sibling worktree on a new synced branch
                    - `agy-pin`:          toggle pin state on the active agy session
                    - `agy-resume`:       open the Kitty Resume overlay (pinned sessions first)
                    - `agy-overlay`:      launch an external script in a Kitty overlay with
                                          HYPERAGY_APP_PID, HYPERAGY_APP_CWD, and
                                          HYPERAGY_KITTY_WINDOW_ID
                    - `text`:             inject payload text without Enter
                    - `key`:              send one or more key chords via send_key
    payload       Text, mode name, `|`-separated model list, or key chords.

Examples:
    map ctrl+m       kitten app_shortcut.py agy ctrl+m       stash-cmd /model
    map ctrl+shift+p kitten app_shortcut.py agy ctrl+shift+p agy-mode plan
    map ctrl+p       kitten app_shortcut.py agy ctrl+p       agy-cycle-model Gemini Neon|Gemini Helium|Orchestrator
    map shift+tab    kitten app_shortcut.py agy shift+tab    agy-cycle-effort
    map alt+x        kitten app_shortcut.py agy alt+x        agy-stash
    map alt+w        kitten app_shortcut.py agy alt+w        agy-worktree
    map alt+k        kitten app_shortcut.py agy alt+k        agy-pin
    map alt+r        kitten app_shortcut.py agy alt+r        agy-resume
"""

from __future__ import annotations

import copy
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import time
from typing import Any

from kittens.tui.handler import result_handler

_POLL_INTERVAL_S = 0.06
_INSTANT_CMD_GRACE_S = 0.45
_MAX_WATCH_S = 300.0
_MAX_CLEAR_ATTEMPTS = 3
_CLEAR_RETRY_IDLE_S = 0.25
_CLEAR_TIMEOUT_S = 3.0

_MODE_POLL_INTERVAL_S = 0.08
_MODE_STEP_WAIT_S = 0.35
_MODE_MAX_STEPS = 5

_EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max")
_EFFORT_OPTIMISTIC_TTL_S = 2.0
_SETTINGS_LEASE_TTL_S = 25.0
_SETTINGS_RESTORE_WAIT_S = 2.0

_DEFAULT_MODEL_CYCLE = (
    "Gemini Neon",
    "Gemini Helium",
    "Orchestrator",
)
_MODEL_OPTIMISTIC_TTL_S = 3.0
_MODEL_PICKER_WAIT_S = 2.0
_MODEL_FILTER_WAIT_S = 1.2
_MODEL_CYCLE_TIMEOUT_S = 15.0

_ORCH_STEP_WAIT_S = 0.35
_ORCH_MAX_STEPS = 6
_ORCH_MAX_EXEC_TABS = 4
_PLANNER_FOCUSED_EFFORT_RE = re.compile(
    r"Planner\b(?:(?!\bExecutor\b).)*?\bEffort\b(?:(?!\bExecutor\b).)*?\[(none|minimal|low|medium|high|xhigh|max)\]",
    re.I | re.S,
)
_EXECUTOR_FOCUSED_EFFORT_RE = re.compile(
    r"Executor\b(?:(?!\bKeyboard:).)*?\bEffort\b(?:(?!\bKeyboard:).)*?\[(none|minimal|low|medium|high|xhigh|max)\]",
    re.I | re.S,
)
_ORCH_EFFORT_PICKER_RE = re.compile(r"\bPlanner\b.*?\bEffort\b", re.I | re.S)
_EFFORT_PAREN_RE = re.compile(r"\((none|minimal|low|medium|high|xhigh|max)\)\s*$", re.I)
_EFFORT_SUFFIX_RE = re.compile(r"-(none|minimal|low|medium|high|xhigh|max)$", re.I)
_OVERLAY_MARKERS = (
    "Switch Model",
    "Search:",
    "Set Effort",
    "esc Go Back",
    "Esc to cancel",
    "↑/↓ Navigate",
)

_CUSTOM_MODE_RE = re.compile(r"\[(default|accept-edits|auto|plan)\]")
_BUILTIN_MODE_RE = re.compile(r"(?:^|\s)(accept-edits|auto|plan)\s*·")
_EFFORT_LEVEL_PAT = r"(?:none|minimal|low|medium|high|xhigh|max)"
_CUSTOM_MODEL_EFFORT_RE = re.compile(
    rf"(?:^|\s{{2,}})((?:[A-Za-z0-9._()/-]| (?! ))+?)\s*\(({_EFFORT_LEVEL_PAT})(?:/({_EFFORT_LEVEL_PAT}))?\)\s*$",
    re.I,
)
_BUILTIN_MODEL_EFFORT_RE = re.compile(
    r"(?:·|^)\s*([A-Za-z0-9][A-Za-z0-9 ._-]*?)\s*·\s*(none|minimal|low|medium|high|xhigh|max)\s*$",
    re.I,
)
_CUSTOM_MODEL_ONLY_RE = re.compile(
    r"[─━|]\d*[kKmM]?─\s{2,}([A-Za-z0-9][A-Za-z0-9 ._()/-]*?)\s*$"
)
_BUILTIN_ORCHESTRATOR_RE = re.compile(
    r"(?:·|\s{4,})\s*(Orchestrator(?:\s*\([^)]+\))?)\s*$",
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


_MAX_BELOW_PROMPT_BOXES = 3


def _is_top_divider(line: str) -> bool:
    return len(line) >= 10 and set(line) == {"─"}


def _is_bottom_divider(line: str) -> bool:
    return len(line) >= 10 and line.startswith("────") and line.endswith("──")


def _last_bottom_divider_index(lines: list[str]) -> int:
    for idx in range(len(lines) - 1, -1, -1):
        if _is_bottom_divider(lines[idx]):
            return idx
    return -1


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

    candidate_bottom = bottom_idx
    for _ in range(_MAX_BELOW_PROMPT_BOXES + 1):
        top_idx = -1
        for i in range(candidate_bottom - 1, max(-1, candidate_bottom - 30), -1):
            if _is_top_divider(lines[i].rstrip()):
                top_idx = i
                break
        if top_idx < 0 or candidate_bottom - top_idx < 2:
            return -1, -1

        box_lines = lines[top_idx + 1 : candidate_bottom]
        if box_lines[0].rstrip().startswith(">"):
            return top_idx, candidate_bottom

        if any(marker in ln for ln in box_lines for marker in _OVERLAY_MARKERS):
            return -1, -1

        if top_idx < 2 or top_idx < search_floor:
            return -1, -1
        candidate_bottom = top_idx

    return -1, -1


def _has_bottom_overlay(lines: list[str], bottom_idx: int) -> bool:
    below = [ln.rstrip() for ln in lines[bottom_idx + 1 :] if ln.strip()]
    if any(marker in ln for ln in below for marker in _OVERLAY_MARKERS):
        return True
    last_div = _last_bottom_divider_index(below)
    if last_div >= 0:
        banner_lines = [ln for ln in below[:last_div] if not _is_top_divider(ln)]
        status_lines = below[last_div + 1 :]
        return len(banner_lines) > 6 or len(status_lines) > 5
    return len(below) > 5


def _parse_agy_prompt(
    screen_text: str, ansi_text: str | None = None
) -> tuple[bool, str, int]:
    """Parse agy's prompt box from screen text.

    Returns (prompt_visible, draft_text, line_count).
    """
    lines = screen_text.splitlines()
    top_idx, bottom_idx = _find_prompt_bounds(lines)
    if top_idx < 0 or _has_bottom_overlay(lines, bottom_idx):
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

    raw_below = [ln.rstrip() for ln in lines[bottom_idx + 1 :] if ln.strip()]
    last_div = _last_bottom_divider_index(raw_below)
    status_lines = (
        raw_below[last_div + 1 :]
        if (last_div >= 0 and last_div + 1 < len(raw_below))
        else raw_below
    )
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
                if em.group(3):
                    info["executor_effort"] = em.group(3).lower()
            else:
                eb = _BUILTIN_MODEL_EFFORT_RE.search(ln)
                if eb:
                    info["model"] = eb.group(1).strip()
                    info["effort"] = eb.group(2).lower()

        if "model" not in info:
            mo = _CUSTOM_MODEL_ONLY_RE.search(ln) or _BUILTIN_ORCHESTRATOR_RE.search(ln)
            if mo:
                info["model"] = mo.group(1).strip()

    # Built-in status line omits mode name when in default mode.
    if "mode" not in info and ("effort" in info or "model" in info):
        info["mode"] = "default"

    return info


def _effort_levels_for_model(model_name: str, current_effort: str) -> list[str]:
    return ["medium", "high"]


def _next_effort(
    model_name: str, current_effort: str, *, first_press: bool = False
) -> str:
    levels = _effort_levels_for_model(model_name, current_effort)
    cur = current_effort.lower()
    if first_press:
        if cur == "medium" and "high" in levels:
            return "high"
        if cur == "high" and "medium" in levels:
            return "medium"
    if cur in levels:
        return levels[(levels.index(cur) + 1) % len(levels)]
    return levels[0]


def _orchestrator_effort_levels(model_name: str, current_effort: str) -> list[str]:
    levels = _effort_levels_for_model(model_name, current_effort)
    if "medium" in levels and "high" in levels and "high/medium" not in levels:
        levels.insert(levels.index("medium") + 1, "high/medium")
    return levels


def _orchestrator_current_level(
    planner_effort: str, executor_effort: str, levels: list[str]
) -> str:
    p = planner_effort.strip().lower()
    e = executor_effort.strip().lower()
    if p == "high" and e == "medium" and "high/medium" in levels:
        return "high/medium"
    return p


def _next_orchestrator_effort(
    model_name: str,
    planner_effort: str,
    executor_effort: str = "",
    *,
    first_press: bool = False,
) -> str:
    levels = _orchestrator_effort_levels(model_name, planner_effort)
    cur = _orchestrator_current_level(planner_effort, executor_effort, levels)
    if first_press and cur == "high" and "medium" in levels:
        return "medium"
    if cur in levels:
        return levels[(levels.index(cur) + 1) % len(levels)]
    return levels[0]


def _parse_orchestrator_effort_choice(chosen: str) -> tuple[str, str]:
    val = chosen.strip().lower()
    if "/" in val:
        planner_part, executor_part = val.split("/", 1)
        return planner_part.strip(), executor_part.strip()
    return val, val


def _default_settings_path(settings_path: Path | None = None) -> Path:
    if settings_path is not None:
        return settings_path
    override = os.environ.get("HYPERAGY_SETTINGS_PATH", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".gemini" / "antigravity-cli" / "settings.json"


def _default_effort_dir(effort_dir: Path | None = None) -> Path:
    if effort_dir is not None:
        return effort_dir
    override = os.environ.get("HYPERAGY_EFFORT_DIR", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".cache" / "hyperagy" / "effort"


def _read_proc_info(pid: int) -> tuple[str, str, int, int] | None:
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


def _read_proc_starttime(pid: int | None) -> int | None:
    if pid is None or pid <= 1:
        return None
    info = _read_proc_info(pid)
    return info[3] if info is not None else None


def _nudge_agy_statusline(pid: int | None) -> bool:
    """Send SIGWINCH to a live agy process so it re-runs its statusLine script."""
    if pid is None or pid <= 1:
        return False
    info = _read_proc_info(pid)
    if info is None or info[0] != "agy" or info[1] in ("Z", "X"):
        return False
    try:
        os.kill(pid, signal.SIGWINCH)
        return True
    except Exception:
        return False


def _settings_stat_sig(path: Path) -> tuple[int, int, int] | None:
    try:
        st = os.stat(path)
        return st.st_ino, st.st_mtime_ns, st.st_size
    except Exception:
        return None


def _write_json_atomic(
    path: Path, data: dict[str, Any], *, mode: int | None = None
) -> None:
    real = Path(os.path.realpath(path)) if (path.exists() or path.is_symlink()) else path
    real.parent.mkdir(parents=True, exist_ok=True)
    tmp = real.with_name(f".{real.name}.{os.getpid()}.{time.monotonic_ns()}.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, real)
    finally:
        tmp.unlink(missing_ok=True)


def _prune_expired_leases(leases: Any, now_wall: float) -> dict[str, Any]:
    if not isinstance(leases, dict):
        return {}
    live: dict[str, Any] = {}
    for lid, entry in leases.items():
        if not isinstance(lid, str) or not isinstance(entry, dict):
            continue
        try:
            expires_at = float(entry.get("expiresAt", 0.0))
        except (TypeError, ValueError):
            continue
        if expires_at > now_wall:
            live[lid] = entry
    return live


def _acquire_settings_effort_lease(
    window_id: int,
    agy_pid: int | None,
    *,
    settings_path: Path | None = None,
    effort_dir: Path | None = None,
    now: float | None = None,
) -> str | None:
    """Snapshot baseline settings keys under lock and acquire a restore lease."""
    resolved_settings = _default_settings_path(settings_path)
    resolved_effort_dir = _default_effort_dir(effort_dir)
    resolved_effort_dir.mkdir(parents=True, exist_ok=True)
    lock_path = resolved_effort_dir / ".settings.lock"
    baseline_path = resolved_effort_dir / ".settings_baseline.json"
    now_wall = time.time() if now is None else now

    with lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            baseline: dict[str, Any] | None = None
            if baseline_path.exists():
                try:
                    loaded = json.loads(baseline_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        baseline = loaded
                except Exception:
                    baseline = None

            live_leases = _prune_expired_leases(
                baseline.get("leases") if baseline else None, now_wall
            )

            if not live_leases:
                settings_existed = resolved_settings.exists()
                cur: dict[str, Any] = {}
                if settings_existed:
                    try:
                        loaded_settings = json.loads(
                            resolved_settings.read_text(encoding="utf-8")
                        )
                    except Exception:
                        return None
                    if not isinstance(loaded_settings, dict):
                        return None
                    cur = loaded_settings

                baseline = {
                    "leases": {},
                    "settingsExisted": settings_existed,
                    "hadModel": "model" in cur,
                    "model": copy.deepcopy(cur.get("model")),
                    "hadOrchestrator": "orchestrator" in cur,
                    "orchestrator": copy.deepcopy(cur.get("orchestrator")),
                }

            assert baseline is not None
            lease_id = f"{os.getpid()}-{window_id}-{time.monotonic_ns()}"
            live_leases[lease_id] = {
                "windowId": window_id,
                "agyPid": agy_pid,
                "expiresAt": now_wall + _SETTINGS_LEASE_TTL_S,
            }
            baseline["leases"] = live_leases
            _write_json_atomic(baseline_path, baseline)
            return lease_id
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _release_settings_effort_lease(
    lease_id: str | None,
    *,
    restore: bool = True,
    settings_path: Path | None = None,
    effort_dir: Path | None = None,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Release a restore lease and restore global settings once no leases remain."""
    if not lease_id:
        return None
    resolved_settings = _default_settings_path(settings_path)
    resolved_effort_dir = _default_effort_dir(effort_dir)
    resolved_effort_dir.mkdir(parents=True, exist_ok=True)
    lock_path = resolved_effort_dir / ".settings.lock"
    baseline_path = resolved_effort_dir / ".settings_baseline.json"
    now_wall = time.time() if now is None else now

    with lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            observed: dict[str, Any] | None = None
            orig_mode = 0o600
            if resolved_settings.exists():
                try:
                    real_settings = Path(os.path.realpath(resolved_settings))
                    orig_mode = stat.S_IMODE(os.stat(real_settings).st_mode)
                    loaded_settings = json.loads(
                        real_settings.read_text(encoding="utf-8")
                    )
                    if isinstance(loaded_settings, dict):
                        observed = loaded_settings
                except Exception:
                    observed = None

            if not baseline_path.exists():
                return observed
            try:
                baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
            except Exception:
                baseline = None
            if not isinstance(baseline, dict):
                return observed

            leases = _prune_expired_leases(baseline.get("leases"), now_wall)
            leases.pop(lease_id, None)

            if leases:
                baseline["leases"] = leases
                _write_json_atomic(baseline_path, baseline)
                return observed

            baseline_path.unlink(missing_ok=True)
            if restore and observed is not None:
                restored = copy.deepcopy(observed)
                if baseline.get("hadModel"):
                    restored["model"] = copy.deepcopy(baseline.get("model"))
                else:
                    restored.pop("model", None)

                if baseline.get("hadOrchestrator"):
                    restored["orchestrator"] = copy.deepcopy(
                        baseline.get("orchestrator")
                    )
                else:
                    restored.pop("orchestrator", None)

                if not baseline.get("settingsExisted", True) and not restored:
                    resolved_settings.unlink(missing_ok=True)
                elif restored != observed:
                    _write_json_atomic(resolved_settings, restored, mode=orig_mode)

            return observed
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _read_session_effort(
    agy_pid: int | None,
    agy_start: int | None = None,
    *,
    effort_dir: Path | None = None,
) -> dict[str, Any] | None:
    if agy_pid is None or agy_pid <= 1:
        return None
    path = _default_effort_dir(effort_dir) / f"{agy_pid}.json"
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


def _format_model_with_effort(role_model: str, effort: str) -> str:
    base = _EFFORT_PAREN_RE.sub("", role_model.strip()).strip()
    base = _EFFORT_SUFFIX_RE.sub("", base).strip()
    if not base:
        return ""
    eff = effort.strip().lower()
    if not eff:
        return base
    label = "XHigh" if eff == "xhigh" else eff.capitalize()
    return f"{base} ({label})"


def _resolve_session_role_string(
    raw_role: str, target_effort: str
) -> str:
    if not raw_role:
        return ""
    m = _EFFORT_PAREN_RE.search(raw_role) or _EFFORT_SUFFIX_RE.search(raw_role)
    if m and m.group(1).lower() == target_effort.lower():
        return raw_role
    return _format_model_with_effort(raw_role, target_effort)


def _write_session_effort(
    agy_pid: int,
    agy_start: int | None,
    planner_target: str,
    executor_target: str,
    *,
    observed_settings: dict[str, Any] | None = None,
    settings_path: Path | None = None,
    effort_dir: Path | None = None,
    model_name: str = "",
) -> None:
    resolved_settings = _default_settings_path(settings_path)
    resolved_effort_dir = _default_effort_dir(effort_dir)
    observed_orch = (
        observed_settings.get("orchestrator")
        if isinstance(observed_settings, dict)
        and isinstance(observed_settings.get("orchestrator"), dict)
        else {}
    )

    raw_planner = (
        str(observed_orch.get("planner") or "").strip()
        or _read_orchestrator_role("planner", resolved_settings)
        or _orchestrator_role_model(model_name, "planner", resolved_settings)
    )
    raw_executor = (
        str(observed_orch.get("executor") or "").strip()
        or _read_orchestrator_role("executor", resolved_settings)
        or _orchestrator_role_model(model_name, "executor", resolved_settings)
    )

    planner_str = _resolve_session_role_string(raw_planner, planner_target)
    executor_str = _resolve_session_role_string(raw_executor, executor_target)

    payload: dict[str, Any] = {
        "pid": agy_pid,
        "planner": planner_str,
        "executor": executor_str,
        "plannerEffort": planner_target.strip().lower(),
        "executorEffort": executor_target.strip().lower(),
    }
    if agy_start is not None:
        payload["startTime"] = agy_start
    _write_json_atomic(resolved_effort_dir / f"{agy_pid}.json", payload)


def _clear_session_effort(
    agy_pid: int | None, *, effort_dir: Path | None = None
) -> None:
    if agy_pid is None or agy_pid <= 1:
        return
    path = _default_effort_dir(effort_dir) / f"{agy_pid}.json"
    try:
        path.unlink(missing_ok=True)
    except Exception:
        pass


def _is_orchestrator_model(model_name: str) -> bool:
    return model_name.strip().lower().startswith("orchestrator")


def _read_orchestrator_role(
    role: str, settings_path: Path | None = None
) -> str:
    """Return configured model string for an Orchestrator role from agy settings."""
    path = _default_settings_path(settings_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return str((data.get("orchestrator") or {}).get(role) or "").strip()
    except Exception:
        return ""


def _read_orchestrator_effort(
    model_name: str, settings_path: Path | None = None, *, role: str = "planner"
) -> str:
    """Return configured effort for an Orchestrator role from agy settings."""
    role_val = _read_orchestrator_role(role, settings_path)
    if role_val:
        m = _EFFORT_PAREN_RE.search(role_val) or _EFFORT_SUFFIX_RE.search(role_val)
        if m:
            return m.group(1).lower()
    return "medium" if role == "executor" else "high"


def _orchestrator_role_model(
    model_name: str, role: str, settings_path: Path | None = None
) -> str:
    """Resolve the Planner or Executor model name from an Orchestrator label or settings."""
    m = re.search(r"\(([^)]+)\)\s*$", model_name.strip())
    if m:
        parts = [p.strip() for p in m.group(1).split("/")]
        if len(parts) >= 2:
            return parts[0] if role == "planner" else parts[1]
        if role == "planner" and parts[0]:
            return parts[0]
    return _read_orchestrator_role(role, settings_path)


def _clamp_effort_for_model(model_name: str, target_effort: str) -> str:
    """Clamp target_effort down to the closest supported level for model_name."""
    levels = _effort_levels_for_model(model_name, "")
    tgt = target_effort.strip().lower()
    if tgt in levels or tgt not in _EFFORT_ORDER:
        return tgt
    tgt_idx = _EFFORT_ORDER.index(tgt)
    eligible = [lv for lv in levels if _EFFORT_ORDER.index(lv) <= tgt_idx]
    return eligible[-1] if eligible else levels[0]


def _parse_focused_planner_effort(screen_text: str) -> str | None:
    m = _PLANNER_FOCUSED_EFFORT_RE.search(screen_text)
    return m.group(1).lower() if m else None


def _parse_focused_executor_effort(screen_text: str) -> str | None:
    m = _EXECUTOR_FOCUSED_EFFORT_RE.search(screen_text)
    return m.group(1).lower() if m else None


def _has_orchestrator_effort_picker(screen_text: str) -> bool:
    return bool(_ORCH_EFFORT_PICKER_RE.search(screen_text))


def _is_model_picker_open(screen_text: str) -> bool:
    return (
        "Switch Model" in screen_text
        or "Search:" in screen_text
        or "Go Back" in screen_text
    )


def _begin_picker_close(w: Any, state: dict[str, Any], tick_now: float) -> None:
    """Send initial Escape from a filtered picker and track two-step dismissal."""
    w.send_key("escape")
    state["phase"] = "closing"
    state["close_sent_at"] = tick_now
    state["close_escapes"] = 1


def _advance_picker_closing(
    boss: Any,
    window_id: int,
    w: Any,
    state: dict[str, Any],
    scr: str,
    vis: bool,
    cur_text: str,
    effective_draft: str,
    tick_now: float,
) -> None:
    """Dismiss a two-step Switch Model picker (Clear search -> Go Back) and restore draft."""
    if vis:
        if effective_draft and not cur_text:
            w.paste_text(effective_draft)
        _cancel_stash(boss, window_id)
        return
    if (
        state["close_escapes"] < 2
        and _is_model_picker_open(scr)
        and (
            "Go Back" in scr
            or tick_now - state["close_sent_at"] >= _ORCH_STEP_WAIT_S
        )
    ):
        w.send_key("escape")
        state["close_escapes"] += 1
        state["close_sent_at"] = tick_now
        state["phase"] = "waiting_return"


def _effort_step_direction(current_effort: str, target_effort: str) -> str | None:
    cur = current_effort.strip().lower()
    tgt = target_effort.strip().lower()
    if cur not in _EFFORT_ORDER or tgt not in _EFFORT_ORDER or cur == tgt:
        return None
    return "right" if _EFFORT_ORDER.index(tgt) > _EFFORT_ORDER.index(cur) else "left"


def _default_agent_mode() -> str:
    try:
        settings_path = _default_settings_path()
        data = json.loads(settings_path.read_text(encoding="utf-8"))
        mode = str(data.get("agentMode") or "").strip().lower()
        if mode in ("accept-edits", "auto", "default"):
            return mode
    except Exception:
        pass
    return "default"


def _read_agy_prompt(window: Any) -> tuple[bool, str, int]:
    return _parse_agy_prompt(window.as_text(), window.as_text(as_ansi=True))


def _clear_prompt(
    window: Any, text: str, line_count: int, *, fallback_backspace: bool = False
) -> None:
    lines = max(1, line_count)
    for _ in range(lines + 1):
        window.send_key("down")
    if fallback_backspace:
        window.send_key("ctrl+e")
        delete_count = len(text) + lines + 4
        window.write_to_child(b"\x7f" * delete_count)
        return
    for i in range(lines):
        window.send_key("ctrl+e")
        window.send_key("ctrl+u")
        if i < lines - 1:
            window.write_to_child(b"\x7f")


def _init_clear_state(draft: str, now: float) -> dict[str, Any]:
    """Initialize progress-tracking state for prompt clearing."""
    return {
        "clear_attempts": 1 if draft else 0,
        "clear_started_at": now,
        "clear_last_len": len(draft),
        "clear_last_progress_at": now,
    }


def _advance_clearing(
    window: Any,
    state: dict[str, Any],
    vis: bool,
    cur_text: str,
    cur_lines: int,
    now: float,
) -> str:
    """Advance the prompt-clearing phase without cancelling while text is draining."""
    if vis and not cur_text:
        return "cleared"
    if now - state["clear_started_at"] >= _CLEAR_TIMEOUT_S:
        return "failed"
    if not vis:
        return "pending"
    if len(cur_text) < state["clear_last_len"]:
        state["clear_last_len"] = len(cur_text)
        state["clear_last_progress_at"] = now
        return "pending"
    if now - state["clear_last_progress_at"] >= _CLEAR_RETRY_IDLE_S:
        if state["clear_attempts"] < _MAX_CLEAR_ATTEMPTS:
            state["clear_attempts"] += 1
            state["clear_last_len"] = len(cur_text)
            state["clear_last_progress_at"] = now
            _clear_prompt(window, cur_text, cur_lines, fallback_backspace=True)
            return "pending"
        return "failed"
    return "pending"


def _boss_store(boss: Any, attr: str) -> dict[Any, Any]:
    store = getattr(boss, attr, None)
    if store is None:
        store = {}
        setattr(boss, attr, store)
    return store


def _cancel_stash(boss: Any, window_id: int) -> str:
    """Cancel any active stash watcher and return its pending draft (if any)."""
    from kitty.fast_data_types import remove_timer

    cleanups = _boss_store(boss, "_app_shortcut_stash_cleanups")
    cleanup = cleanups.pop(window_id, None)
    stashes = _boss_store(boss, "_app_shortcut_stashes")
    entry = stashes.pop(window_id, None)
    try:
        if entry is not None:
            timer_id, pending_draft = entry
            if timer_id is not None:
                remove_timer(timer_id)
            return pending_draft
        return ""
    finally:
        if cleanup is not None:
            cleanup()


def _handoff_stash(boss: Any, window_id: int) -> str:
    """Cancel the active stash timer but keep its pending draft for the next chained step."""
    pending = _cancel_stash(boss, window_id)
    if pending:
        _boss_store(boss, "_app_shortcut_stashes")[window_id] = (None, pending)
    return pending


def _cancel_effort_restore_timer(
    boss: Any,
    window_id: int,
    *,
    release_lease: bool = True,
    restore: bool = True,
) -> None:
    from kitty.fast_data_types import remove_timer

    timers = _boss_store(boss, "_app_shortcut_effort_restore_timers")
    entry = timers.pop(window_id, None)
    if entry is None:
        return
    timer_id, lease_id, _on_restored, settings_path, effort_dir = entry
    if timer_id is not None:
        remove_timer(timer_id)
    if release_lease and lease_id:
        _release_settings_effort_lease(
            lease_id,
            restore=restore,
            settings_path=settings_path,
            effort_dir=effort_dir,
        )


def _schedule_settings_restore(
    boss: Any,
    window_id: int,
    lease_id: str | None,
    pre_write_sig: tuple[int, int, int] | None,
    *,
    on_restored: Any = None,
    settings_path: Path | None = None,
    effort_dir: Path | None = None,
    timeout_s: float = _SETTINGS_RESTORE_WAIT_S,
) -> None:
    resolved_settings = _default_settings_path(settings_path)
    resolved_effort_dir = _default_effort_dir(effort_dir)

    if _settings_stat_sig(resolved_settings) != pre_write_sig:
        observed = _release_settings_effort_lease(
            lease_id,
            restore=True,
            settings_path=resolved_settings,
            effort_dir=resolved_effort_dir,
        )
        if on_restored is not None:
            on_restored(observed)
        return

    from kitty.fast_data_types import add_timer, remove_timer

    started_at = time.monotonic()
    timers = _boss_store(boss, "_app_shortcut_effort_restore_timers")

    def on_tick(timer_id: int | None) -> None:
        sig_changed = _settings_stat_sig(resolved_settings) != pre_write_sig
        timed_out = time.monotonic() - started_at >= timeout_s
        if not sig_changed and not timed_out:
            return
        timers.pop(window_id, None)
        if timer_id is not None:
            remove_timer(timer_id)
        observed = _release_settings_effort_lease(
            lease_id,
            restore=True,
            settings_path=resolved_settings,
            effort_dir=resolved_effort_dir,
        )
        if on_restored is not None:
            on_restored(observed)

    timer_id = add_timer(on_tick, _POLL_INTERVAL_S, True)
    timers[window_id] = (
        timer_id,
        lease_id,
        on_restored,
        resolved_settings,
        resolved_effort_dir,
    )


def _cancel_mode_timer(boss: Any, window_id: int) -> None:
    from kitty.fast_data_types import remove_timer

    timers = _boss_store(boss, "_app_shortcut_mode_timers")
    timer_id = timers.pop(window_id, None)
    if timer_id is not None:
        remove_timer(timer_id)


def _cancel_clear_timer(boss: Any, window_id: int) -> None:
    from kitty.fast_data_types import remove_timer

    timers = _boss_store(boss, "_app_shortcut_clear_timers")
    timer_id = timers.pop(window_id, None)
    if timer_id is not None:
        remove_timer(timer_id)


def _compute_stash_toggle(draft: str, existing_stash: str) -> tuple[str, str]:
    """Return (new_stash, text_to_restore) for manual prompt stash toggling."""
    if draft and not existing_stash:
        return draft, ""
    if not draft and existing_stash:
        return "", existing_stash
    if draft and existing_stash:
        return draft, existing_stash
    return "", ""


def _run_prepend_cmd(
    boss: Any,
    window: Any,
    apps: set[str],
    fallback_key: str,
    cmd_text: str,
) -> None:
    from kitty.fast_data_types import add_timer

    visible, draft, line_count = _read_agy_prompt(window)
    if not visible:
        window.send_key(fallback_key)
        return

    cmd = cmd_text.strip()
    if not cmd:
        return

    window_id = window.id
    _cancel_clear_timer(boss, window_id)
    _cancel_stash(boss, window_id)

    if not draft.strip():
        window.write_to_child(cmd)
        window.send_key("enter")
        return

    # Avoid double-prefixing if the prompt already starts with the same command.
    if draft == cmd or draft.startswith(f"{cmd} ") or draft.startswith(f"{cmd}\n"):
        window.send_key("enter")
        return

    combined = f"{cmd} {draft}"
    _clear_prompt(window, draft, line_count)
    state: dict[str, Any] = _init_clear_state(draft, time.monotonic())

    def on_tick(timer_id: int | None) -> None:
        w = boss.window_id_map.get(window_id)
        if w is None or w.destroyed or not _matches_foreground_app(w, apps):
            _cancel_clear_timer(boss, window_id)
            return

        vis, cur_text, cur_lines = _read_agy_prompt(w)
        status = _advance_clearing(w, state, vis, cur_text, cur_lines, time.monotonic())
        if status == "cleared":
            w.paste_text(combined)
            w.send_key("enter")
            _cancel_clear_timer(boss, window_id)
        elif status == "failed":
            if vis and not cur_text:
                w.paste_text(draft)
            _cancel_clear_timer(boss, window_id)

    timer_id = add_timer(on_tick, _POLL_INTERVAL_S, True)
    _boss_store(boss, "_app_shortcut_clear_timers")[window_id] = timer_id


def _run_stash_cmd(
    boss: Any,
    window: Any,
    apps: set[str],
    fallback_key: str,
    cmd_text: str,
    *,
    before_cmd_send: Any = None,
    on_cmd_sent: Any = None,
    on_abort: Any = None,
    on_complete: Any = None,
    restore_draft: bool = True,
) -> None:
    from kitty.fast_data_types import add_timer

    visible, draft, line_count = _read_agy_prompt(window)
    if not visible:
        if on_abort is not None:
            on_abort()
        window.send_key(fallback_key)
        return

    window_id = window.id
    inherited_draft = _cancel_stash(boss, window_id)
    effective_draft = inherited_draft or draft

    watch_without_draft = on_complete is not None
    grace_s = _INSTANT_CMD_GRACE_S
    if (
        cmd_text.strip() == "/model"
        and before_cmd_send is None
        and on_cmd_sent is None
        and on_complete is None
    ):
        agy_pid = _foreground_app_pid(window, apps)
        agy_start = _read_proc_starttime(agy_pid)
        if agy_pid is not None and _read_session_effort(agy_pid, agy_start) is not None:
            resolved_settings = _default_settings_path()
            pre_sig_holder: list[tuple[int, int, int] | None] = [None]

            def _capture_model_sig() -> None:
                pre_sig_holder[0] = _settings_stat_sig(resolved_settings)

            def _clear_on_model_change() -> None:
                if _settings_stat_sig(resolved_settings) != pre_sig_holder[0]:
                    _clear_session_effort(agy_pid)
                    _nudge_agy_statusline(agy_pid)

            before_cmd_send = _capture_model_sig
            on_complete = _clear_on_model_change
            watch_without_draft = True
            grace_s = _MODEL_PICKER_WAIT_S

    if not effective_draft:
        if before_cmd_send is not None:
            before_cmd_send()
        window.write_to_child(cmd_text)
        window.send_key("enter")
        if on_cmd_sent is not None:
            on_cmd_sent()
        if not watch_without_draft:
            return

    now = time.monotonic()
    if effective_draft and draft:
        _clear_prompt(window, draft, line_count)
        initial_phase = "clearing"
        cmd_sent = False
        cmd_sent_at = 0.0
    elif effective_draft:
        # Prompt is already empty from an in-flight stash; inject immediately and preserve draft.
        if before_cmd_send is not None:
            before_cmd_send()
        window.write_to_child(cmd_text)
        window.send_key("enter")
        cmd_sent = True
        if on_cmd_sent is not None:
            on_cmd_sent()
        initial_phase = "waiting_overlay"
        cmd_sent_at = now
    else:
        initial_phase = "waiting_overlay"
        cmd_sent = True
        cmd_sent_at = now

    state: dict[str, Any] = {
        "phase": initial_phase,
        "started_at": now,
        "cmd_sent": cmd_sent,
        "cmd_sent_at": cmd_sent_at,
        **_init_clear_state(draft if effective_draft else "", now),
    }

    def _cleanup() -> None:
        if not state["cmd_sent"] and on_abort is not None:
            on_abort()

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
            status = _advance_clearing(w, state, vis, cur_text, cur_lines, now)
            if status == "cleared":
                if before_cmd_send is not None:
                    before_cmd_send()
                w.write_to_child(cmd_text)
                w.send_key("enter")
                state["cmd_sent"] = True
                if on_cmd_sent is not None:
                    on_cmd_sent()
                state["phase"] = "waiting_overlay"
                state["cmd_sent_at"] = now
            elif status == "failed":
                if vis and not cur_text and effective_draft:
                    w.paste_text(effective_draft)
                _cancel_stash(boss, window_id)
            return

        if phase == "waiting_overlay":
            if not vis:
                state["phase"] = "waiting_return"
            elif now - state["cmd_sent_at"] >= grace_s and not cur_text:
                if on_complete is not None:
                    if restore_draft:
                        if effective_draft:
                            w.paste_text(effective_draft)
                        _cancel_stash(boss, window_id)
                    else:
                        _handoff_stash(boss, window_id)
                    on_complete()
                else:
                    if effective_draft:
                        w.paste_text(effective_draft)
                    _cancel_stash(boss, window_id)
            return

        if phase == "waiting_return":
            if vis:
                if on_complete is not None:
                    if restore_draft:
                        if effective_draft and not cur_text:
                            w.paste_text(effective_draft)
                        _cancel_stash(boss, window_id)
                    else:
                        _handoff_stash(boss, window_id)
                    on_complete()
                else:
                    if effective_draft and not cur_text:
                        w.paste_text(effective_draft)
                    _cancel_stash(boss, window_id)

    timer_id = add_timer(on_tick, _POLL_INTERVAL_S, True)
    _boss_store(boss, "_app_shortcut_stashes")[window_id] = (timer_id, effective_draft)
    _boss_store(boss, "_app_shortcut_stash_cleanups")[window_id] = _cleanup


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


def _apply_standalone_effort(
    boss: Any,
    window: Any,
    apps: set[str],
    fallback_key: str,
    chosen: str,
    *,
    settings_path: Path | None = None,
    effort_dir: Path | None = None,
    on_complete: Any = None,
    restore_draft: bool = True,
) -> None:
    visible, _, _ = _read_agy_prompt(window)
    if not visible:
        window.send_key(fallback_key)
        return

    window_id = window.id
    resolved_settings = _default_settings_path(settings_path)
    resolved_effort_dir = _default_effort_dir(effort_dir)
    agy_pid = _foreground_app_pid(window, apps)
    lease_id = _acquire_settings_effort_lease(
        window_id,
        agy_pid,
        settings_path=resolved_settings,
        effort_dir=resolved_effort_dir,
    )
    _cancel_effort_restore_timer(boss, window_id, release_lease=True, restore=False)

    pre_sig_holder: list[tuple[int, int, int] | None] = [None]

    def before_cmd_send() -> None:
        pre_sig_holder[0] = _settings_stat_sig(resolved_settings)

    def on_cmd_sent() -> None:
        _schedule_settings_restore(
            boss,
            window_id,
            lease_id,
            pre_sig_holder[0],
            settings_path=resolved_settings,
            effort_dir=resolved_effort_dir,
        )

    def on_abort() -> None:
        _release_settings_effort_lease(
            lease_id,
            restore=True,
            settings_path=resolved_settings,
            effort_dir=resolved_effort_dir,
        )

    _run_stash_cmd(
        boss,
        window,
        apps,
        fallback_key,
        f"/effort {chosen}",
        before_cmd_send=before_cmd_send,
        on_cmd_sent=on_cmd_sent,
        on_abort=on_abort,
        on_complete=on_complete,
        restore_draft=restore_draft,
    )


def _apply_orchestrator_effort(
    boss: Any,
    window: Any,
    apps: set[str],
    fallback_key: str,
    target_effort: str,
    executor_target: str | None = None,
    *,
    settings_path: Path | None = None,
    effort_dir: Path | None = None,
    model_name: str = "",
) -> None:
    from kitty.fast_data_types import add_timer

    visible, draft, line_count = _read_agy_prompt(window)
    if not visible:
        return

    exec_target = executor_target or target_effort
    window_id = window.id
    resolved_settings = _default_settings_path(settings_path)
    resolved_effort_dir = _default_effort_dir(effort_dir)
    agy_pid = _foreground_app_pid(window, apps)
    agy_start = _read_proc_starttime(agy_pid)
    lease_id = _acquire_settings_effort_lease(
        window_id,
        agy_pid,
        settings_path=resolved_settings,
        effort_dir=resolved_effort_dir,
    )
    inherited_draft = _cancel_stash(boss, window_id)
    _cancel_effort_restore_timer(boss, window_id, release_lease=True, restore=False)
    effective_draft = inherited_draft or draft
    now = time.monotonic()

    if draft:
        _clear_prompt(window, draft, line_count)
        initial_phase = "clearing"
        picker_wait_started = 0.0
    else:
        window.write_to_child("/model")
        window.send_key("enter")
        initial_phase = "waiting_picker"
        picker_wait_started = now

    orch_row_re = re.compile(r"^\s*>\s*Orchestrator(?:\s|$|\()", re.M | re.I)

    state: dict[str, Any] = {
        "phase": initial_phase,
        "started_at": now,
        "picker_wait_started": picker_wait_started,
        "filter_sent_at": 0.0,
        "focus_wait_started": 0.0,
        "focus_sent_at": 0.0,
        "focus_retries": 0,
        "step_sent_at": 0.0,
        "last_effort": "",
        "steps": 0,
        "retries": 0,
        "executor_tabs": 0,
        "last_tab_screen": "",
        "left_planner_effort": False,
        "close_sent_at": 0.0,
        "close_escapes": 0,
        "committed": False,
        "pre_commit_sig": None,
        "lease_handed_off": False,
        **_init_clear_state(draft, now),
    }

    def _cleanup() -> None:
        if not state["lease_handed_off"]:
            _release_settings_effort_lease(
                lease_id,
                restore=True,
                settings_path=resolved_settings,
                effort_dir=resolved_effort_dir,
            )

    def start_executor_or_commit(w: Any, scr: str, tick_now: float) -> None:
        if "Executor" in scr:
            w.send_key("tab")
            state["phase"] = "waiting_executor_focus"
            state["executor_tabs"] = 1
            state["last_tab_screen"] = scr
            state["left_planner_effort"] = _parse_focused_planner_effort(scr) is None
            state["focus_sent_at"] = tick_now
        else:
            commit_picker(w, scr, tick_now)

    def begin_stepping_or_done(
        w: Any,
        scr: str,
        tick_now: float,
        focused: str,
        desired: str,
        next_phase: str,
        on_done: Any,
    ) -> None:
        if focused == desired:
            on_done(w, scr, tick_now)
            return
        direction = _effort_step_direction(focused, desired)
        if direction:
            w.send_key(direction)
            state["last_effort"] = focused
            state["steps"] = 1
            state["retries"] = 0
            state["step_sent_at"] = tick_now
            state["phase"] = next_phase
        else:
            on_done(w, scr, tick_now)

    def step_focused_effort(
        w: Any,
        scr: str,
        tick_now: float,
        focused: str | None,
        desired: str,
        on_done: Any,
    ) -> None:
        if focused == desired:
            on_done(w, scr, tick_now)
        elif focused is not None and focused != state["last_effort"]:
            state["last_effort"] = focused
            state["retries"] = 0
            direction = _effort_step_direction(focused, desired)
            if direction and state["steps"] < _ORCH_MAX_STEPS:
                w.send_key(direction)
                state["steps"] += 1
                state["step_sent_at"] = tick_now
            else:
                on_done(w, scr, tick_now)
        elif tick_now - state["step_sent_at"] >= _ORCH_STEP_WAIT_S:
            if state["retries"] < 1 and focused is not None:
                direction = _effort_step_direction(focused, desired)
                if direction:
                    state["retries"] += 1
                    w.send_key(direction)
                    state["step_sent_at"] = tick_now
                else:
                    on_done(w, scr, tick_now)
            else:
                on_done(w, scr, tick_now)

    def commit_picker(w: Any, _scr: str, _tick_now: float) -> None:
        state["pre_commit_sig"] = _settings_stat_sig(resolved_settings)
        state["committed"] = True
        w.send_key("enter")
        state["phase"] = "waiting_return"

    def on_tick(timer_id: int | None) -> None:
        w = boss.window_id_map.get(window_id)
        tick_now = time.monotonic()
        if (
            w is None
            or w.destroyed
            or not _matches_foreground_app(w, apps)
            or tick_now - state["started_at"] > _MODEL_CYCLE_TIMEOUT_S
        ):
            _cancel_stash(boss, window_id)
            return

        scr = w.as_text()
        ansi_scr = w.as_text(as_ansi=True)
        vis, cur_text, cur_lines = _parse_agy_prompt(scr, ansi_scr)
        phase = state["phase"]

        if phase == "clearing":
            status = _advance_clearing(w, state, vis, cur_text, cur_lines, tick_now)
            if status == "cleared":
                w.write_to_child("/model")
                w.send_key("enter")
                state["phase"] = "waiting_picker"
                state["picker_wait_started"] = tick_now
            elif status == "failed":
                if vis and not cur_text and effective_draft:
                    w.paste_text(effective_draft)
                _cancel_stash(boss, window_id)
            return

        if phase == "waiting_picker":
            picker_open = not vis and (
                "Search:" in scr or _has_orchestrator_effort_picker(scr)
            )
            if picker_open:
                if _has_orchestrator_effort_picker(scr):
                    w.send_key("tab")
                    state["phase"] = "waiting_focus"
                    state["focus_wait_started"] = tick_now
                    state["focus_sent_at"] = tick_now
                    state["focus_retries"] = 0
                elif "Planner" in scr:
                    # Preliminary loading frame (e.g. `Planner [Neon] Carbon`) before Effort UI mounts.
                    if tick_now - state["picker_wait_started"] >= _MODEL_PICKER_WAIT_S:
                        w.send_key("escape")
                        state["phase"] = "waiting_return"
                else:
                    w.write_to_child("Orchestrator")
                    state["phase"] = "waiting_filter"
                    state["filter_sent_at"] = tick_now
            elif tick_now - state["picker_wait_started"] >= _MODEL_PICKER_WAIT_S:
                if not vis:
                    w.send_key("escape")
                    state["phase"] = "waiting_return"
                else:
                    if not cur_text and effective_draft:
                        w.paste_text(effective_draft)
                    _cancel_stash(boss, window_id)
            return

        if phase == "waiting_filter":
            if _has_orchestrator_effort_picker(scr) and orch_row_re.search(scr):
                w.send_key("tab")
                state["phase"] = "waiting_focus"
                state["focus_wait_started"] = tick_now
                state["focus_sent_at"] = tick_now
                state["focus_retries"] = 0
            elif tick_now - state["filter_sent_at"] >= _MODEL_FILTER_WAIT_S:
                _begin_picker_close(w, state, tick_now)
            return

        if phase == "waiting_focus":
            focused = _parse_focused_planner_effort(scr)
            if focused is not None:
                begin_stepping_or_done(
                    w, scr, tick_now, focused, target_effort, "stepping", start_executor_or_commit
                )
                return

            exec_focused = _parse_focused_executor_effort(scr)
            if exec_focused is not None:
                begin_stepping_or_done(
                    w, scr, tick_now, exec_focused, exec_target, "stepping_executor", commit_picker
                )
                return

            if tick_now - state["focus_wait_started"] >= _MODEL_FILTER_WAIT_S:
                w.send_key("escape")
                state["phase"] = "waiting_return"
            elif (
                tick_now - state["focus_sent_at"] >= _ORCH_STEP_WAIT_S
                and state["focus_retries"] < 2
                and _has_orchestrator_effort_picker(scr)
            ):
                w.send_key("tab")
                state["focus_retries"] += 1
                state["focus_sent_at"] = tick_now
            return

        if phase == "stepping":
            step_focused_effort(
                w,
                scr,
                tick_now,
                _parse_focused_planner_effort(scr),
                target_effort,
                start_executor_or_commit,
            )
            return

        if phase == "waiting_executor_focus":
            focused = _parse_focused_executor_effort(scr)
            if focused is not None:
                begin_stepping_or_done(
                    w, scr, tick_now, focused, exec_target, "stepping_executor", commit_picker
                )
                return

            planner_focused = _parse_focused_planner_effort(scr)
            if planner_focused is None:
                state["left_planner_effort"] = True
            elif state["left_planner_effort"]:
                commit_picker(w, scr, tick_now)
                return

            timed_out = tick_now - state["focus_sent_at"] >= _ORCH_STEP_WAIT_S
            screen_advanced = scr != state["last_tab_screen"] and (
                state["executor_tabs"] > 1 or state["left_planner_effort"]
            )
            if screen_advanced or timed_out:
                if state["executor_tabs"] < _ORCH_MAX_EXEC_TABS:
                    w.send_key("tab")
                    state["executor_tabs"] += 1
                    state["last_tab_screen"] = scr
                    state["focus_sent_at"] = tick_now
                elif timed_out:
                    commit_picker(w, scr, tick_now)
            return

        if phase == "stepping_executor":
            step_focused_effort(
                w,
                scr,
                tick_now,
                _parse_focused_executor_effort(scr),
                exec_target,
                commit_picker,
            )
            return

        if phase == "closing":
            _advance_picker_closing(
                boss, window_id, w, state, scr, vis, cur_text, effective_draft, tick_now
            )
            return

        if phase == "waiting_return":
            if vis:
                if effective_draft and not cur_text:
                    w.paste_text(effective_draft)
                if state["committed"]:
                    def _on_orch_restored(observed: dict[str, Any] | None) -> None:
                        if agy_pid is not None:
                            _write_session_effort(
                                agy_pid,
                                agy_start,
                                target_effort,
                                exec_target,
                                observed_settings=observed,
                                settings_path=resolved_settings,
                                effort_dir=resolved_effort_dir,
                                model_name=model_name,
                            )
                            _nudge_agy_statusline(agy_pid)

                    state["lease_handed_off"] = True
                    _schedule_settings_restore(
                        boss,
                        window_id,
                        lease_id,
                        state["pre_commit_sig"],
                        on_restored=_on_orch_restored,
                        settings_path=resolved_settings,
                        effort_dir=resolved_effort_dir,
                    )
                _cancel_stash(boss, window_id)

    timer_id = add_timer(on_tick, _POLL_INTERVAL_S, True)
    _boss_store(boss, "_app_shortcut_stashes")[window_id] = (timer_id, effective_draft)
    _boss_store(boss, "_app_shortcut_stash_cleanups")[window_id] = _cleanup


def _run_agy_cycle_effort(
    boss: Any, window: Any, apps: set[str], fallback_key: str
) -> None:
    overlays = _boss_store(boss, "_app_shortcut_effort_overlays")
    window_id = window.id
    existing_overlay_id = overlays.get(window_id)
    if existing_overlay_id is not None:
        overlay_win = boss.window_id_map.get(existing_overlay_id)
        if overlay_win is not None and not overlay_win.destroyed:
            overlay_win.send_key("shift+tab")
            return
        overlays.pop(window_id, None)

    screen_text = window.as_text()
    visible, _, _ = _parse_agy_prompt(screen_text)
    if not visible:
        window.send_key(fallback_key)
        return

    status = _parse_agy_status(screen_text)
    model_name = status.get("model", "")
    screen_effort = status.get("effort", "")
    screen_executor_effort = status.get("executor_effort", "")
    is_orch = _is_orchestrator_model(model_name)

    if not is_orch and not screen_effort:
        # Model has fixed reasoning effort or status line wasn't readable; open /effort picker.
        _run_stash_cmd(boss, window, apps, fallback_key, "/effort")
        return

    agy_pid = _foreground_app_pid(window, apps)
    agy_start = _read_proc_starttime(agy_pid)
    session_effort = _read_session_effort(agy_pid, agy_start) if is_orch else None

    now = time.monotonic()
    optimistic = _boss_store(boss, "_app_shortcut_effort_cache")
    cached = optimistic.get(window_id)
    ttl = _MODEL_OPTIMISTIC_TTL_S if is_orch else _EFFORT_OPTIMISTIC_TTL_S
    current_effort = ""
    current_executor_effort = ""
    used_optimistic_cache = False
    if cached is not None:
        if len(cached) == 4:
            cached_model, cached_effort, cached_exec_effort, cached_at = cached
        else:
            cached_model, cached_effort, cached_at = cached
            cached_exec_effort = ""
        if cached_model == model_name and now - cached_at <= ttl:
            current_effort = cached_effort
            current_executor_effort = cached_exec_effort
            used_optimistic_cache = True
    if not current_effort:
        current_effort = (
            (
                screen_effort
                or str((session_effort or {}).get("plannerEffort") or "").strip().lower()
                or _read_orchestrator_effort(model_name)
            )
            if is_orch
            else screen_effort
        )
    if is_orch and not current_executor_effort:
        current_executor_effort = (
            screen_executor_effort
            or str((session_effort or {}).get("executorEffort") or "").strip().lower()
            or _read_orchestrator_effort(model_name, role="executor")
        )

    if is_orch:
        levels = _orchestrator_effort_levels(model_name, current_effort)
        initial_target = _next_orchestrator_effort(
            model_name,
            current_effort,
            current_executor_effort,
            first_press=True,
        )
    else:
        levels = _effort_levels_for_model(model_name, current_effort)
        initial_target = _next_effort(model_name, current_effort, first_press=True)
    preselected_idx = (
        levels.index(initial_target) if initial_target in levels else 0
    )

    def on_overlay_done(data: Any, target_wid: int, b: Any) -> None:
        _boss_store(b, "_app_shortcut_effort_overlays").pop(target_wid, None)
        chosen = (
            str(data.get("effort") or "").strip().lower()
            if isinstance(data, dict)
            else ""
        )
        if not chosen:
            return
        w = b.window_id_map.get(target_wid)
        if w is None or w.destroyed or not _matches_foreground_app(w, apps):
            return
        if is_orch:
            planner_model = _orchestrator_role_model(model_name, "planner") or model_name
            executor_model = _orchestrator_role_model(model_name, "executor")
            raw_planner, raw_executor = _parse_orchestrator_effort_choice(chosen)
            planner_target = _clamp_effort_for_model(planner_model, raw_planner)
            executor_target = (
                _clamp_effort_for_model(executor_model, raw_executor)
                if executor_model
                else raw_executor
            )
            if (
                used_optimistic_cache
                and planner_target == current_effort
                and executor_target == current_executor_effort
            ):
                return
            _boss_store(b, "_app_shortcut_effort_cache")[target_wid] = (
                model_name,
                planner_target,
                executor_target,
                time.monotonic(),
            )
            _apply_orchestrator_effort(
                b,
                w,
                apps,
                fallback_key,
                planner_target,
                executor_target=executor_target,
            )
        else:
            if chosen == current_effort:
                return
            _boss_store(b, "_app_shortcut_effort_cache")[target_wid] = (
                model_name,
                chosen,
                "",
                time.monotonic(),
            )
            _apply_standalone_effort(b, w, apps, fallback_key, chosen)

    def on_overlay_removed(target_wid: int, b: Any) -> None:
        _boss_store(b, "_app_shortcut_effort_overlays").pop(target_wid, None)

    overlay_win = boss.run_kitten_with_metadata(
        "effort_overlay.py",
        args=[",".join(levels), str(preselected_idx)],
        window=window,
        custom_callback=on_overlay_done,
        action_on_removal=on_overlay_removed,
    )
    if overlay_win is not None:
        overlays[window_id] = overlay_win.id


def _match_model_in_list(current_model: str, models: list[str]) -> str | None:
    cur = current_model.strip().lower()
    if not cur or not models:
        return None
    for m in models:
        if m.strip().lower() == cur:
            return m
    best_match: str | None = None
    best_len = -1
    for m in models:
        ml = m.strip().lower()
        if (cur.startswith(ml + " ") or cur.startswith(ml + "(")) and len(ml) > best_len:
            best_match = m
            best_len = len(ml)
    return best_match


def _next_model(current_model: str, models: list[str]) -> str:
    matched = _match_model_in_list(current_model, models)
    if matched is not None:
        return models[(models.index(matched) + 1) % len(models)]
    return models[0]


def _apply_model_selection(
    boss: Any,
    window: Any,
    apps: set[str],
    target_model: str,
    *,
    on_complete: Any = None,
    restore_draft: bool = True,
) -> None:
    from kitty.fast_data_types import add_timer

    visible, draft, line_count = _read_agy_prompt(window)
    if not visible:
        return

    window_id = window.id
    now = time.monotonic()
    inherited_draft = _cancel_stash(boss, window_id)
    effective_draft = inherited_draft or draft

    if draft:
        _clear_prompt(window, draft, line_count)
        initial_phase = "clearing"
        picker_wait_started = 0.0
    else:
        window.write_to_child("/model")
        window.send_key("enter")
        initial_phase = "waiting_picker"
        picker_wait_started = now

    search_re = re.compile(rf"Search:\s*{re.escape(target_model)}", re.I)
    row_re = re.compile(
        rf"^\s*>\s*{re.escape(target_model)}(?:\s|$|\()", re.M | re.I
    )

    state: dict[str, Any] = {
        "phase": initial_phase,
        "started_at": now,
        "picker_wait_started": picker_wait_started,
        "filter_sent_at": 0.0,
        "close_sent_at": 0.0,
        "close_escapes": 0,
        "selected": False,
        **_init_clear_state(draft, now),
    }

    def on_tick(timer_id: int | None) -> None:
        w = boss.window_id_map.get(window_id)
        tick_now = time.monotonic()
        if (
            w is None
            or w.destroyed
            or not _matches_foreground_app(w, apps)
            or tick_now - state["started_at"] > _MODEL_CYCLE_TIMEOUT_S
        ):
            _cancel_stash(boss, window_id)
            return

        scr = w.as_text()
        ansi_scr = w.as_text(as_ansi=True)
        vis, cur_text, cur_lines = _parse_agy_prompt(scr, ansi_scr)
        phase = state["phase"]

        if phase == "clearing":
            status = _advance_clearing(w, state, vis, cur_text, cur_lines, tick_now)
            if status == "cleared":
                w.write_to_child("/model")
                w.send_key("enter")
                state["phase"] = "waiting_picker"
                state["picker_wait_started"] = tick_now
            elif status == "failed":
                if vis and not cur_text and effective_draft:
                    w.paste_text(effective_draft)
                _cancel_stash(boss, window_id)
            return

        if phase == "waiting_picker":
            if not vis and "Search:" in scr:
                w.write_to_child(target_model)
                state["phase"] = "waiting_filter"
                state["filter_sent_at"] = tick_now
            elif tick_now - state["picker_wait_started"] >= _MODEL_PICKER_WAIT_S:
                if not vis:
                    w.send_key("escape")
                    state["phase"] = "waiting_return"
                else:
                    if not cur_text and effective_draft:
                        w.paste_text(effective_draft)
                    _cancel_stash(boss, window_id)
            return

        if phase == "waiting_filter":
            if search_re.search(scr) and row_re.search(scr):
                w.send_key("enter")
                state["selected"] = True
                state["phase"] = "waiting_return"
            elif tick_now - state["filter_sent_at"] >= _MODEL_FILTER_WAIT_S:
                _begin_picker_close(w, state, tick_now)
            return

        if phase == "closing":
            _advance_picker_closing(
                boss, window_id, w, state, scr, vis, cur_text, effective_draft, tick_now
            )
            return

        if phase == "waiting_return":
            if vis:
                if on_complete is not None and state["selected"]:
                    if restore_draft:
                        if effective_draft and not cur_text:
                            w.paste_text(effective_draft)
                        _cancel_stash(boss, window_id)
                    else:
                        _handoff_stash(boss, window_id)
                    on_complete()
                else:
                    if effective_draft and not cur_text:
                        w.paste_text(effective_draft)
                    _cancel_stash(boss, window_id)

    timer_id = add_timer(on_tick, _POLL_INTERVAL_S, True)
    _boss_store(boss, "_app_shortcut_stashes")[window_id] = (timer_id, effective_draft)


def _run_agy_cycle_model(
    boss: Any, window: Any, apps: set[str], fallback_key: str, models: list[str]
) -> None:
    overlays = _boss_store(boss, "_app_shortcut_model_overlays")
    window_id = window.id
    existing_overlay_id = overlays.get(window_id)
    if existing_overlay_id is not None:
        overlay_win = boss.window_id_map.get(existing_overlay_id)
        if overlay_win is not None and not overlay_win.destroyed:
            overlay_win.send_key("ctrl+p")
            return
        overlays.pop(window_id, None)

    screen_text = window.as_text()
    visible, _, _ = _parse_agy_prompt(screen_text)
    if not visible:
        window.send_key(fallback_key)
        return

    current_model = _parse_agy_status(screen_text).get("model", "")
    now = time.monotonic()
    optimistic = _boss_store(boss, "_app_shortcut_model_cache")
    cached = optimistic.get(window_id)
    if cached is not None:
        cached_model, cached_at = cached
        if now - cached_at <= _MODEL_OPTIMISTIC_TTL_S:
            current_model = cached_model

    matched_current = _match_model_in_list(current_model, models)
    initial_target = _next_model(current_model, models)
    preselected_idx = models.index(initial_target) if initial_target in models else 0

    def on_overlay_done(data: Any, target_wid: int, b: Any) -> None:
        _boss_store(b, "_app_shortcut_model_overlays").pop(target_wid, None)
        chosen = (
            str(data.get("model") or "").strip() if isinstance(data, dict) else ""
        )
        if not chosen or (
            matched_current and chosen.lower() == matched_current.lower()
        ):
            return
        w = b.window_id_map.get(target_wid)
        if w is None or w.destroyed or not _matches_foreground_app(w, apps):
            return
        _boss_store(b, "_app_shortcut_model_cache")[target_wid] = (
            chosen,
            time.monotonic(),
        )
        _apply_model_selection(b, w, apps, chosen)

    def on_overlay_removed(target_wid: int, b: Any) -> None:
        _boss_store(b, "_app_shortcut_model_overlays").pop(target_wid, None)

    overlay_win = boss.run_kitten_with_metadata(
        "model_overlay.py",
        args=["|".join(models), str(preselected_idx)],
        window=window,
        custom_callback=on_overlay_done,
        action_on_removal=on_overlay_removed,
    )
    if overlay_win is not None:
        overlays[window_id] = overlay_win.id


def _run_agy_send_with_model(
    boss: Any,
    window: Any,
    apps: set[str],
    fallback_key: str,
    target_model: str,
    target_effort: str,
    message: str,
) -> None:
    screen_text = window.as_text()
    visible, _, _ = _parse_agy_prompt(screen_text)
    if not visible:
        window.send_key(fallback_key)
        return

    status = _parse_agy_status(screen_text)
    current_model = status.get("model", "")
    current_effort = status.get("effort", "").strip().lower()
    window_id = window.id
    now = time.monotonic()
    cached = _boss_store(boss, "_app_shortcut_model_cache").get(window_id)
    if cached is not None:
        cached_model, cached_at = cached
        if now - cached_at <= _MODEL_OPTIMISTIC_TTL_S:
            current_model = cached_model

    need_model = _match_model_in_list(current_model, [target_model]) is None
    normalized_effort = target_effort.strip().lower()
    need_effort = (
        bool(normalized_effort)
        and not _is_orchestrator_model(target_model)
        and (need_model or current_effort != normalized_effort)
    )

    def _send_message() -> None:
        w = boss.window_id_map.get(window_id)
        if w is None or w.destroyed or not _matches_foreground_app(w, apps):
            _cancel_stash(boss, window_id)
            return
        _run_stash_cmd(boss, w, apps, fallback_key, message)

    def _apply_effort_then_send() -> None:
        w = boss.window_id_map.get(window_id)
        if w is None or w.destroyed or not _matches_foreground_app(w, apps):
            _cancel_stash(boss, window_id)
            return
        if need_effort:
            _apply_standalone_effort(
                boss,
                w,
                apps,
                fallback_key,
                normalized_effort,
                on_complete=_send_message,
                restore_draft=False,
            )
        else:
            _send_message()

    if need_model:
        def _after_model() -> None:
            _boss_store(boss, "_app_shortcut_model_cache")[window_id] = (
                target_model,
                time.monotonic(),
            )
            _apply_effort_then_send()

        _apply_model_selection(
            boss,
            window,
            apps,
            target_model,
            on_complete=_after_model,
            restore_draft=False,
        )
    else:
        _apply_effort_then_send()


def _run_agy_stash(
    boss: Any, window: Any, apps: set[str], fallback_key: str
) -> None:
    from kitty.fast_data_types import add_timer

    visible, draft, line_count = _read_agy_prompt(window)
    if not visible:
        window.send_key(fallback_key)
        return

    window_id = window.id
    manual_stashes = _boss_store(boss, "_app_shortcut_manual_stashes")
    existing = manual_stashes.get(window_id, "")
    new_stash, to_restore = _compute_stash_toggle(draft, existing)

    if not draft and not to_restore:
        window.send_key(fallback_key)
        return

    if new_stash:
        manual_stashes[window_id] = new_stash
    else:
        manual_stashes.pop(window_id, None)

    _cancel_clear_timer(boss, window_id)

    if not draft:
        window.paste_text(to_restore)
        return

    _clear_prompt(window, draft, line_count)
    state: dict[str, Any] = _init_clear_state(draft, time.monotonic())

    def on_tick(timer_id: int | None) -> None:
        w = boss.window_id_map.get(window_id)
        if w is None or w.destroyed or not _matches_foreground_app(w, apps):
            _cancel_clear_timer(boss, window_id)
            return

        vis, cur_text, cur_lines = _read_agy_prompt(w)
        status = _advance_clearing(w, state, vis, cur_text, cur_lines, time.monotonic())
        if status == "cleared":
            if to_restore:
                w.paste_text(to_restore)
            _cancel_clear_timer(boss, window_id)
        elif status == "failed":
            _cancel_clear_timer(boss, window_id)

    timer_id = add_timer(on_tick, _POLL_INTERVAL_S, True)
    _boss_store(boss, "_app_shortcut_clear_timers")[window_id] = timer_id


def _read_proc_env_var(pid: int, key: str) -> str:
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except Exception:
        return ""
    prefix = f"{key}=".encode("utf-8")
    for entry in raw.split(b"\x00"):
        if entry.startswith(prefix):
            return entry[len(prefix) :].decode("utf-8", errors="surrogateescape")
    return ""


def _foreground_app_context(window: Any, apps: set[str]) -> tuple[str, str]:
    """Return `(cwd, PATH)` for the foreground matching process in `window`."""
    cwd = ""
    path_env = ""
    for proc in window.child.foreground_processes:
        cmdline = proc.get("cmdline") or []
        if not (cmdline and os.path.basename(cmdline[0]) in apps):
            continue
        pid = proc.get("pid")
        proc_cwd = proc.get("cwd")
        if isinstance(proc_cwd, str) and proc_cwd:
            cwd = proc_cwd
        elif isinstance(pid, int) and pid > 0:
            try:
                cwd = os.readlink(f"/proc/{pid}/cwd")
            except Exception:
                pass
        if isinstance(pid, int) and pid > 0:
            path_env = _read_proc_env_var(pid, "PATH")
        break

    if not cwd:
        cwd = getattr(window, "cwd_of_child", None) or ""
    if not path_env:
        path_env = os.environ.get("PATH", "")
    return cwd, path_env


def _foreground_app_pid(window: Any, apps: set[str]) -> int | None:
    """Return the PID of the first matching foreground process in `window`, or None."""
    child = getattr(window, "child", None)
    procs = getattr(child, "foreground_processes", None) or ()
    for proc in procs:
        cmdline = proc.get("cmdline") or []
        if not (cmdline and os.path.basename(cmdline[0]) in apps):
            continue
        pid = proc.get("pid")
        if isinstance(pid, int) and pid > 0:
            return pid
    return None


def _foreground_app_name(window: Any, apps: set[str]) -> str | None:
    child = getattr(window, "child", None)
    procs = getattr(child, "foreground_processes", None) or ()
    for proc in procs:
        cmdline = proc.get("cmdline") or []
        if cmdline:
            name = os.path.basename(cmdline[0])
            if name in apps:
                return name
    return None


def _run_copilot_command(window: Any, command: str) -> None:
    """Run a slash command while keeping Copilot's native draft stash available."""
    window.send_key("ctrl+s")
    window.write_to_child(command)
    window.send_key("enter")


def _toggle_copilot_pin(window: Any) -> bool:
    pid = _foreground_app_pid(window, {"copilot"})
    if pid is None:
        return False
    bridge_path = Path.home() / ".omp" / "agent" / "session-bridge" / f"{pid}.json"
    try:
        bridge = json.loads(bridge_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    session_id = bridge.get("sessionId") if isinstance(bridge, dict) else None
    if not isinstance(session_id, str) or not session_id.strip():
        return False

    copilot_home = Path(os.environ.get("COPILOT_HOME") or (Path.home() / ".copilot"))
    pins_path = copilot_home / "hyperagy-pins.json"
    lock_path = pins_path.with_suffix(".json.lock")
    pins_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            try:
                pins = json.loads(pins_path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                pins = []
            if not isinstance(pins, list) or any(not isinstance(item, str) for item in pins):
                return False
            pin_set = {item.strip() for item in pins if item.strip()}
            if session_id in pin_set:
                pin_set.remove(session_id)
            else:
                pin_set.add(session_id)
            tmp_path = pins_path.with_name(f".{pins_path.name}.{os.getpid()}.tmp")
            tmp_path.write_text(
                json.dumps(sorted(pin_set), indent=2) + "\n", encoding="utf-8"
            )
            os.replace(tmp_path, pins_path)
            return True
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _build_worktree_launch_args(
    cwd: str, path_env: str, cli_bin: str, source_window_id: int
) -> list[str]:
    return [
        "--type=tab",
        f"--source-window=id:{source_window_id}",
        f"--cwd={cwd}",
        f"--env=PATH={path_env}",
        "--",
        cli_bin,
    ]


def _run_copilot_worktree(
    boss: Any, window: Any, apps: set[str], fallback_key: str
) -> None:
    overlays = _boss_store(boss, "_app_shortcut_worktree_overlays")
    window_id = window.id
    existing_overlay_id = overlays.get(window_id)
    if existing_overlay_id is not None:
        overlay_win = boss.window_id_map.get(existing_overlay_id)
        if overlay_win is not None and not overlay_win.destroyed:
            return
        overlays.pop(window_id, None)

    cwd, path_env = _foreground_app_context(window, apps)

    def on_overlay_done(data: Any, target_wid: int, b: Any) -> None:
        _boss_store(b, "_app_shortcut_worktree_overlays").pop(target_wid, None)
        if not isinstance(data, dict) or data.get("action") != "launch":
            return
        target_cwd = str(data.get("cwd") or "")
        if not target_cwd:
            return
        launch_path = str(data.get("path_env") or path_env or os.environ.get("PATH", ""))
        cli_bin = str(data.get("agy_bin") or "copilot")
        _schedule_launch(
            b, _build_worktree_launch_args(target_cwd, launch_path, cli_bin, target_wid)
        )

    def on_overlay_removed(target_wid: int, b: Any) -> None:
        _boss_store(b, "_app_shortcut_worktree_overlays").pop(target_wid, None)

    overlay_win = boss.run_kitten_with_metadata(
        "worktree_overlay.py",
        args=[cwd, path_env, "copilot"],
        window=window,
        custom_callback=on_overlay_done,
        action_on_removal=on_overlay_removed,
    )
    if overlay_win is not None:
        overlays[window_id] = overlay_win.id


def _handle_copilot_shortcut(
    boss: Any,
    window: Any,
    apps: set[str],
    fallback_key: str,
    mode: str,
    payload: list[str],
) -> None:
    if mode == "agy-stash":
        window.send_key("ctrl+s")
    elif mode == "agy-worktree":
        _run_copilot_worktree(boss, window, apps, fallback_key)
    elif mode == "agy-pin":
        if not _toggle_copilot_pin(window):
            window.send_key(fallback_key)
    elif mode == "agy-resume":
        _run_copilot_command(window, "/resume")
    elif mode == "agy-mode":
        _run_copilot_command(window, "/plan")
    elif mode in ("agy-cycle-model", "agy-cycle-effort"):
        _run_copilot_command(window, "/model")
    elif mode == "agy-send-with-model" and payload:
        parts = [part.strip() for part in " ".join(payload).split("|")]
        if len(parts) >= 3 and parts[2]:
            window.send_key("ctrl+s")
            window.write_to_child("|".join(parts[2:]))
            window.send_key("enter")
    elif mode == "stash-cmd" and payload:
        _run_copilot_command(window, " ".join(payload))
    elif mode == "prepend-cmd" and payload:
        _run_copilot_command(window, " ".join(payload))
    else:
        window.send_key(fallback_key)


def _build_overlay_launch_args(
    script_path: str,
    extra_args: list[str],
    cwd: str,
    path_env: str,
    app_pid: int | None,
    source_window_id: int,
) -> list[str]:
    args = [
        "--type=overlay",
        f"--source-window=id:{source_window_id}",
        f"--cwd={cwd}",
        f"--env=PATH={path_env}",
        f"--env=HYPERAGY_APP_CWD={cwd}",
        f"--env=HYPERAGY_KITTY_WINDOW_ID={source_window_id}",
    ]
    if app_pid is not None:
        args.append(f"--env=HYPERAGY_APP_PID={app_pid}")
    args.extend(["--", os.path.expanduser(script_path), *extra_args])
    return args


def _run_agy_overlay(
    boss: Any, window: Any, apps: set[str], fallback_key: str, payload: list[str]
) -> None:
    if not payload:
        return
    visible, _, _ = _parse_agy_prompt(window.as_text())
    if not visible:
        window.send_key(fallback_key)
        return
    cwd, path_env = _foreground_app_context(window, apps)
    app_pid = _foreground_app_pid(window, apps)
    script_path = os.path.expanduser(payload[0])
    extra_args = payload[1:]
    boss.launch(
        *_build_overlay_launch_args(
            script_path, extra_args, cwd, path_env, app_pid, window.id
        )
    )


def _schedule_launch(boss: Any, launch_args: list[str]) -> None:
    """Defer boss.launch to the next tick so overlay teardown completes first."""
    try:
        from kitty.fast_data_types import add_timer
    except ImportError:
        boss.launch(*launch_args)
        return

    def _do_launch(_timer_id: int | None) -> None:
        boss.launch(*launch_args)

    add_timer(_do_launch, 0.0, False)


def _build_worktree_launch_args(
    cwd: str, path_env: str, agy_bin: str, source_window_id: int
) -> list[str]:
    return [
        "--type=tab",
        f"--source-window=id:{source_window_id}",
        f"--cwd={cwd}",
        f"--env=PATH={path_env}",
        "--",
        agy_bin,
    ]


def _run_agy_worktree(
    boss: Any, window: Any, apps: set[str], fallback_key: str
) -> None:
    overlays = _boss_store(boss, "_app_shortcut_worktree_overlays")
    window_id = window.id
    existing_overlay_id = overlays.get(window_id)
    if existing_overlay_id is not None:
        overlay_win = boss.window_id_map.get(existing_overlay_id)
        if overlay_win is not None and not overlay_win.destroyed:
            return
        overlays.pop(window_id, None)

    visible, _, _ = _parse_agy_prompt(window.as_text())
    if not visible:
        window.send_key(fallback_key)
        return

    cwd, path_env = _foreground_app_context(window, apps)

    def on_overlay_done(data: Any, target_wid: int, b: Any) -> None:
        _boss_store(b, "_app_shortcut_worktree_overlays").pop(target_wid, None)
        if not isinstance(data, dict) or data.get("action") != "launch":
            return
        target_cwd = str(data.get("cwd") or "")
        if not target_cwd:
            return
        launch_path = str(data.get("path_env") or path_env or os.environ.get("PATH", ""))
        agy_bin = str(data.get("agy_bin") or "agy")
        _schedule_launch(
            b, _build_worktree_launch_args(target_cwd, launch_path, agy_bin, target_wid)
        )

    def on_overlay_removed(target_wid: int, b: Any) -> None:
        _boss_store(b, "_app_shortcut_worktree_overlays").pop(target_wid, None)

    overlay_win = boss.run_kitten_with_metadata(
        "worktree_overlay.py",
        args=[cwd, path_env],
        window=window,
        custom_callback=on_overlay_done,
        action_on_removal=on_overlay_removed,
    )
    if overlay_win is not None:
        overlays[window_id] = overlay_win.id


_SESSION_PINS_MOD: Any | None = None


def _load_session_pins() -> Any:
    """Load agy/session_pins.py lazily without relying on module __file__."""
    global _SESSION_PINS_MOD
    if _SESSION_PINS_MOD is not None:
        return _SESSION_PINS_MOD

    candidates: list[Path] = []
    mod_file = globals().get("__file__")
    if isinstance(mod_file, str) and mod_file:
        candidates.append(
            Path(mod_file).resolve().parent.parent / "agy" / "session_pins.py"
        )
    candidates.append(Path.home() / ".gemini" / "antigravity-cli" / "session_pins.py")

    for path in candidates:
        if not path.is_file():
            continue
        spec = importlib.util.spec_from_file_location("hyperagy_session_pins", path)
        if spec is None or spec.loader is None:
            continue
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _SESSION_PINS_MOD = mod
        return mod

    raise ImportError("Could not locate agy/session_pins.py")


def _run_agy_pin(
    boss: Any, window: Any, apps: set[str], fallback_key: str
) -> None:
    visible, _, _ = _parse_agy_prompt(window.as_text())
    if not visible:
        window.send_key(fallback_key)
        return

    agy_pid = _foreground_app_pid(window, apps)
    if agy_pid is None:
        return

    pins = _load_session_pins()
    conv_id = pins.find_agy_conversation_for_pid(agy_pid)
    if not conv_id:
        return

    pins.toggle_pin(conv_id)
    pins.nudge_agy_statusline(agy_pid)


def _build_resume_tab_launch_args(
    cwd: str,
    path_env: str,
    agy_bin: str,
    conversation_id: str,
    source_window_id: int,
) -> list[str]:
    return [
        "--type=tab",
        f"--source-window=id:{source_window_id}",
        f"--cwd={cwd}",
        f"--env=PATH={path_env}",
        "--",
        agy_bin,
        "--resume",
        conversation_id,
    ]


def _run_agy_resume(
    boss: Any, window: Any, apps: set[str], fallback_key: str
) -> None:
    overlays = _boss_store(boss, "_app_shortcut_resume_overlays")
    window_id = window.id
    existing_overlay_id = overlays.get(window_id)
    if existing_overlay_id is not None:
        overlay_win = boss.window_id_map.get(existing_overlay_id)
        if overlay_win is not None and not overlay_win.destroyed:
            return
        overlays.pop(window_id, None)

    visible, _, _ = _parse_agy_prompt(window.as_text())
    if not visible:
        window.send_key(fallback_key)
        return

    cwd, path_env = _foreground_app_context(window, apps)
    agy_pid = _foreground_app_pid(window, apps)
    pins = _load_session_pins()
    current_conv_id = (
        pins.find_agy_conversation_for_pid(agy_pid) if agy_pid is not None else ""
    )

    def on_overlay_done(data: Any, target_wid: int, b: Any) -> None:
        _boss_store(b, "_app_shortcut_resume_overlays").pop(target_wid, None)
        if not isinstance(data, dict):
            return
        action = data.get("action")
        conv_id = str(data.get("conversation_id") or "").strip()
        if not conv_id:
            return

        if action == "resume":
            if conv_id == current_conv_id:
                return
            w = b.window_id_map.get(target_wid)
            if w is None or w.destroyed or not _matches_foreground_app(w, apps):
                return
            _run_stash_cmd(b, w, apps, fallback_key, f"/resume {conv_id}")
        elif action == "resume_tab":
            raw_cwd = str(data.get("cwd") or "").strip()
            target_cwd = raw_cwd if (raw_cwd and os.path.isdir(raw_cwd)) else cwd
            agy_bin = shutil.which("agy", path=path_env) or "agy"
            _schedule_launch(
                b,
                _build_resume_tab_launch_args(
                    target_cwd, path_env, agy_bin, conv_id, target_wid
                ),
            )

    def on_overlay_removed(target_wid: int, b: Any) -> None:
        _boss_store(b, "_app_shortcut_resume_overlays").pop(target_wid, None)

    overlay_win = boss.run_kitten_with_metadata(
        "resume_overlay.py",
        args=[cwd, current_conv_id, str(agy_pid or "")],
        window=window,
        custom_callback=on_overlay_done,
        action_on_removal=on_overlay_removed,
    )
    if overlay_win is not None:
        overlays[window_id] = overlay_win.id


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

    if _foreground_app_name(window, apps) == "copilot":
        _handle_copilot_shortcut(boss, window, apps, fallback_key, mode, payload)
        return

    if mode == "cmd" and payload:
        window.write_to_child(" ".join(payload))
        window.send_key("enter")
    elif mode == "stash-cmd" and payload:
        _run_stash_cmd(boss, window, apps, fallback_key, " ".join(payload))
    elif mode == "prepend-cmd" and payload:
        _run_prepend_cmd(boss, window, apps, fallback_key, " ".join(payload))
    elif mode == "agy-mode":
        target_mode = payload[0] if payload else "plan"
        _run_agy_mode(boss, window, apps, fallback_key, target_mode)
    elif mode == "agy-cycle-effort":
        _run_agy_cycle_effort(boss, window, apps, fallback_key)
    elif mode == "agy-cycle-model":
        models = [m.strip() for m in " ".join(payload).split("|") if m.strip()]
        if not models:
            models = list(_DEFAULT_MODEL_CYCLE)
        _run_agy_cycle_model(boss, window, apps, fallback_key, models)
    elif mode == "agy-send-with-model" and payload:
        parts = [p.strip() for p in " ".join(payload).split("|")]
        if len(parts) >= 3 and parts[0] and parts[2]:
            _run_agy_send_with_model(
                boss, window, apps, fallback_key, parts[0], parts[1], "|".join(parts[2:])
            )
    elif mode == "agy-stash":
        _run_agy_stash(boss, window, apps, fallback_key)
    elif mode == "agy-worktree":
        _run_agy_worktree(boss, window, apps, fallback_key)
    elif mode == "agy-pin":
        _run_agy_pin(boss, window, apps, fallback_key)
    elif mode == "agy-resume":
        _run_agy_resume(boss, window, apps, fallback_key)
    elif mode == "agy-overlay" and payload:
        _run_agy_overlay(boss, window, apps, fallback_key, payload)
    elif mode == "text" and payload:
        window.write_to_child(" ".join(payload))
    elif mode == "key" and payload:
        for key in payload:
            window.send_key(key)
