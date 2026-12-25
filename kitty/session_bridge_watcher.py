#!/usr/bin/env python3
"""
Kitty global watcher for ~/.omp/agent/session-bridge/*.json.

Instantly acknowledges agy completion waits when a Kitty pane gains focus,
cleans up session files when a Kitty window closes, and periodically reaps
stale/zombie session files.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import signal
from typing import Any, Iterator

try:
    from kitty.fast_data_types import add_timer, patch_color_profiles
except ImportError:  # pragma: no cover - allows importing outside Kitty in unit tests
    add_timer = None  # type: ignore[assignment]
    patch_color_profiles = None  # type: ignore[assignment]

try:
    from kitty.colors import parse_colors
except ImportError:  # pragma: no cover - allows importing outside Kitty in unit tests
    parse_colors = None  # type: ignore[assignment]

SESSIONS_DIR = Path.home() / ".omp" / "agent" / "session-bridge"
BADGES_DIR = Path(
    os.environ.get("HYPERAGY_BADGES_DIR") or (Path.home() / ".cache" / "hyperagy" / "badges")
)
EFFORT_DIR = Path(
    os.environ.get("HYPERAGY_EFFORT_DIR") or (Path.home() / ".cache" / "hyperagy" / "effort")
)
AGY_THEME_PATH = Path(
    os.environ.get("HYPERAGY_AGY_THEME")
    or (Path.home() / ".config" / "kitty" / "kitty-themes" / "agy-sakura.conf")
)
_REAP_INTERVAL_S = 2.0
_CLOSE_RECHECK_DELAY_S = 0.5
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_HEX_COLOR_RE = re.compile(r"^#([0-9a-fA-F]{6})$")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_CMD_PREFIXES = frozenset({"command", "exec", "env"})
_AGY_THEME_CACHE: dict[str, tuple[int, dict[str, int | None], tuple[Any, ...]]] = {}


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


def _is_entry_live(pid: int, data: dict[str, Any]) -> bool:
    if not is_pid_alive(pid):
        return False
    stored_start = data.get("startTime")
    if stored_start is not None:
        info = read_proc_info(pid)
        if info is not None and info[3] != stored_start:
            return False
    return True


def _parse_valid_session(p: Path) -> tuple[int, dict[str, Any]] | None:
    try:
        pid = int(p.stem)
    except ValueError:
        return None
    if pid <= 1:
        _unlink_session_files(p, pid)
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except Exception:
        _unlink_session_files(p, pid)
        return None
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("pid"), int)
        or data.get("pid") != pid
        or not isinstance(data.get("state"), str)
    ):
        _unlink_session_files(p, pid)
        return None
    if not _is_entry_live(pid, data):
        _unlink_session_files(p, pid)
        return None
    return pid, data


def acknowledge_window_completion(
    kitty_pid: int,
    window_id: int,
    sessions_dir: Path | None = None,
) -> int:
    """Clear agy completion waits for a focused Kitty window without touching omp or interactive waits."""
    base_dir = sessions_dir or SESSIONS_DIR
    if not base_dir.exists():
        return 0
    acknowledged = 0
    for p in base_dir.glob("*.json"):
        parsed = _parse_valid_session(p)
        if parsed is None:
            continue
        pid, data = parsed
        if (
            data.get("kittyPid") != kitty_pid
            or data.get("kittyWindowId") != window_id
            or data.get("state") != "waiting"
            or data.get("agyWaitReason") != "completion"
        ):
            continue
        try:
            with _lock_session_file(base_dir, pid):
                if not p.exists():
                    continue
                latest = json.loads(p.read_text(encoding="utf-8"))
                if (
                    not isinstance(latest, dict)
                    or latest.get("kittyPid") != kitty_pid
                    or latest.get("kittyWindowId") != window_id
                    or latest.get("state") != "waiting"
                    or latest.get("agyWaitReason") != "completion"
                ):
                    continue
                latest["state"] = "idle"
                latest.pop("waitingSince", None)
                latest.pop("agyWaitReason", None)
                latest["updatedAt"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                _write_json_atomic(p, latest)
                acknowledged += 1
        except Exception:
            continue
    return acknowledged


def cleanup_closed_window(
    kitty_pid: int,
    window_id: int,
    sessions_dir: Path | None = None,
) -> int:
    """Remove session files belonging to a closed Kitty window as well as any stale entries."""
    base_dir = sessions_dir or SESSIONS_DIR
    if not base_dir.exists():
        return 0
    removed = 0
    for p in base_dir.glob("*.json"):
        try:
            pid = int(p.stem)
        except ValueError:
            continue
        if pid <= 1:
            _unlink_session_files(p, pid)
            removed += 1
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except Exception:
            _unlink_session_files(p, pid)
            removed += 1
            continue
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("pid"), int)
            or data.get("pid") != pid
            or not isinstance(data.get("state"), str)
        ):
            _unlink_session_files(p, pid)
            removed += 1
            continue
        if (
            (data.get("kittyPid") == kitty_pid and data.get("kittyWindowId") == window_id)
            or not _is_entry_live(pid, data)
        ):
            _unlink_session_files(p, pid)
            removed += 1
    return removed


def reap_stale_sessions(sessions_dir: Path | None = None) -> int:
    """Prune dead, zombie, PID-reused, invalid, or corrupt session bridge files."""
    base_dir = sessions_dir or SESSIONS_DIR
    if not base_dir.exists():
        return 0
    removed = 0
    for p in base_dir.glob("*.json"):
        try:
            pid = int(p.stem)
        except ValueError:
            continue
        if pid <= 1:
            _unlink_session_files(p, pid)
            removed += 1
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except Exception:
            _unlink_session_files(p, pid)
            removed += 1
            continue
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("pid"), int)
            or data.get("pid") != pid
            or not isinstance(data.get("state"), str)
        ):
            _unlink_session_files(p, pid)
            removed += 1
            continue
        if not _is_entry_live(pid, data):
            _unlink_session_files(p, pid)
            removed += 1
    return removed


def _should_reap_badge_dir(pid: int, badge_files: list[Path]) -> bool:
    if pid <= 1 or not is_pid_alive(pid):
        return True
    info = read_proc_info(pid)
    if info is None:
        return False
    comm, _state, _ppid, start = info
    if comm != "agy":
        return True
    if not badge_files:
        return True
    has_start_time = False
    for path in badge_files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(data, dict) and data.get("startTime") is not None:
            has_start_time = True
            if data.get("startTime") == start:
                return False
    return has_start_time


def reap_stale_badges(badges_dir: Path | None = None) -> int:
    """Prune per-PID badge directories belonging to dead or PID-reused agy sessions."""
    base_dir = badges_dir or BADGES_DIR
    if not base_dir.exists():
        return 0
    removed = 0
    for entry in base_dir.iterdir():
        if not entry.is_dir():
            continue
        try:
            pid = int(entry.name)
        except ValueError:
            continue
        try:
            badge_files = list(entry.glob("*.json"))
        except Exception:
            continue
        if not _should_reap_badge_dir(pid, badge_files):
            continue
        for p in badge_files:
            try:
                p.unlink(missing_ok=True)
                removed += 1
            except Exception:
                pass
        try:
            entry.rmdir()
        except Exception:
            pass
    return removed


def reap_stale_effort(effort_dir: Path | None = None) -> int:
    """Prune per-PID effort override files belonging to dead or PID-reused agy sessions."""
    base_dir = effort_dir or EFFORT_DIR
    if not base_dir.exists():
        return 0
    removed = 0
    for p in base_dir.glob("*.json"):
        if p.name.startswith("."):
            continue
        try:
            pid = int(p.stem)
        except ValueError:
            continue
        if pid <= 1 or not is_pid_alive(pid):
            p.unlink(missing_ok=True)
            removed += 1
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except Exception:
            p.unlink(missing_ok=True)
            removed += 1
            continue
        if not isinstance(data, dict) or data.get("pid") != pid:
            p.unlink(missing_ok=True)
            removed += 1
            continue
        info = read_proc_info(pid)
        if info is not None:
            stored_start = data.get("startTime")
            if info[0] != "agy" or (
                stored_start is not None and stored_start != info[3]
            ):
                p.unlink(missing_ok=True)
                removed += 1
    return removed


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


def summarize_bridge_state(
    kitty_pid: int,
    window_id: int,
    sessions_dir: Path | None = None,
) -> tuple[tuple[int, int, int], list[tuple[int, str]]]:
    """Return ((waiting, working, total), [(pid, state), ...]) for agy in the target Kitty window."""
    base_dir = sessions_dir or SESSIONS_DIR
    if not base_dir.exists():
        return (0, 0, 0), []

    waiting = 0
    working = 0
    total = 0
    window_agy_sessions: list[tuple[int, str]] = []
    for p in base_dir.glob("*.json"):
        parsed = _parse_valid_session(p)
        if parsed is None:
            continue
        pid, data = parsed
        state = data.get("state", "idle")
        total += 1
        if state == "waiting":
            waiting += 1
        elif state == "working":
            working += 1

        if data.get("kittyPid") == kitty_pid and data.get("kittyWindowId") == window_id:
            info = read_proc_info(pid)
            if info is not None and info[0] == "agy" and info[1] not in ("Z", "X"):
                window_agy_sessions.append((pid, state))

    return (waiting, working, total), window_agy_sessions


def maybe_refresh_window_statusline(
    boss: Any,
    kitty_pid: int,
    window_id: int,
    *,
    force: bool = False,
    sessions_dir: Path | None = None,
) -> int:
    """Nudge idle agy sessions in the window when forced or when bridge counts change."""
    counts, agy_sessions = summarize_bridge_state(kitty_pid, window_id, sessions_dir)
    sig_map: dict[int, tuple[int, int, int]] | None = None
    if boss is not None:
        sig_map = getattr(boss, "_hyperagy_bridge_last_sig_by_win", None)
        if not isinstance(sig_map, dict):
            sig_map = {}
            boss._hyperagy_bridge_last_sig_by_win = sig_map

    if not agy_sessions:
        if sig_map is not None:
            sig_map.pop(window_id, None)
        return 0

    prev_sig = sig_map.get(window_id) if sig_map is not None else None
    if sig_map is not None:
        sig_map[window_id] = counts

    should_nudge = force or (prev_sig is not None and counts != prev_sig)
    if not should_nudge:
        return 0

    nudged = 0
    for pid, state in agy_sessions:
        if state == "idle" and nudge_agy_statusline(pid):
            nudged += 1
    return nudged


def _refresh_active_window_if_focused(boss: Any, kitty_pid: int, *, force: bool = False) -> None:
    active = getattr(boss, "active_window", None) if boss is not None else None
    if (
        active is not None
        and not getattr(active, "destroyed", False)
        and getattr(active, "is_focused", False) is True
    ):
        maybe_refresh_window_statusline(boss, kitty_pid, active.id, force=force)


def _normalize_title(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = _CONTROL_CHAR_RE.sub(" ", raw)
    return " ".join(cleaned.split()).strip()


def collect_agy_tab_titles(
    kitty_pid: int,
    sessions_dir: Path | None = None,
) -> dict[int, tuple[str, str]]:
    """Return {kittyWindowId: (updatedAt, conversationTitle)} for live agy sessions in this Kitty."""
    base_dir = sessions_dir or SESSIONS_DIR
    if not base_dir.exists():
        return {}
    titles: dict[int, tuple[str, str]] = {}
    for p in base_dir.glob("*.json"):
        parsed = _parse_valid_session(p)
        if parsed is None:
            continue
        pid, data = parsed
        if data.get("kittyPid") != kitty_pid:
            continue
        win_id = data.get("kittyWindowId")
        if not isinstance(win_id, int) or isinstance(win_id, bool):
            continue
        info = read_proc_info(pid)
        if info is None or info[0] != "agy" or info[1] in ("Z", "X"):
            continue
        raw_title = data.get("conversationTitle")
        title = _normalize_title(raw_title) if isinstance(raw_title, str) else ""
        updated_at = str(data.get("updatedAt") or "")
        prev = titles.get(win_id)
        if prev is None or updated_at >= prev[0]:
            titles[win_id] = (updated_at, title)
    return titles


def _resolve_tab_agy_title(tab: Any, window_titles: dict[int, tuple[str, str]]) -> str:
    active = getattr(tab, "active_window", None)
    if active is not None and not getattr(active, "destroyed", False):
        active_id = getattr(active, "id", None)
        if isinstance(active_id, int) and active_id in window_titles:
            title = window_titles[active_id][1]
            if title:
                return title

    candidates: list[tuple[str, int, str]] = []
    for win in getattr(tab, "windows", ()) or ():
        if getattr(win, "destroyed", False):
            continue
        win_id = getattr(win, "id", None)
        if not isinstance(win_id, int) or win_id not in window_titles:
            continue
        updated_at, title = window_titles[win_id]
        if title:
            candidates.append((updated_at, win_id, title))
    if not candidates:
        return ""
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[-1][2]


def sync_tab_titles(
    boss: Any,
    kitty_pid: int,
    sessions_dir: Path | None = None,
) -> int:
    """Sync Kitty tab titles to the active agy conversation subject while preserving manual renames."""
    if boss is None:
        return 0
    tabs = list(getattr(boss, "all_tabs", ()) or ())
    if not tabs:
        return 0

    auto_titles = getattr(boss, "_hyperagy_auto_tab_title_by_tab", None)
    if not isinstance(auto_titles, dict):
        auto_titles = {}
        boss._hyperagy_auto_tab_title_by_tab = auto_titles

    window_titles = collect_agy_tab_titles(kitty_pid, sessions_dir)
    live_tab_ids: set[int] = set()
    updated = 0

    for tab in tabs:
        tab_id = getattr(tab, "id", None)
        if not isinstance(tab_id, int) or isinstance(tab_id, bool):
            continue
        live_tab_ids.add(tab_id)
        desired = _resolve_tab_agy_title(tab, window_titles)
        current_name = str(getattr(tab, "name", "") or "")
        last_auto = auto_titles.get(tab_id)

        if current_name and current_name != last_auto:
            auto_titles.pop(tab_id, None)
            continue

        if desired:
            if current_name != desired:
                tab.set_title(desired)
                updated += 1
            auto_titles[tab_id] = desired
        elif last_auto is not None:
            if current_name == last_auto:
                tab.set_title("")
                updated += 1
            auto_titles.pop(tab_id, None)

    for stale_id in [tid for tid in auto_titles if tid not in live_tab_ids]:
        auto_titles.pop(stale_id, None)

    return updated


def _parse_theme_fallback(path: Path) -> tuple[dict[str, int | None], tuple[Any, ...]]:
    colors: dict[str, int | None] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        key, value = parts
        match = _HEX_COLOR_RE.match(value.strip())
        if match:
            colors[key] = int(match.group(1), 16)
    return colors, ()


def _load_agy_theme(
    theme_path: Path | None = None,
) -> tuple[int, dict[str, int | None], tuple[Any, ...]] | None:
    path = theme_path or AGY_THEME_PATH
    try:
        if not path.is_file():
            return None
        mtime_ns = path.stat().st_mtime_ns
    except OSError:
        return None
    cache_key = str(path)
    cached = _AGY_THEME_CACHE.get(cache_key)
    if cached is not None and cached[0] == mtime_ns:
        return cached
    try:
        if parse_colors is not None:
            colors, tbc = parse_colors([cache_key])
        else:
            colors, tbc = _parse_theme_fallback(path)
    except Exception:
        return None
    if not colors:
        return None
    entry = (mtime_ns, dict(colors), tuple(tbc))
    _AGY_THEME_CACHE[cache_key] = entry
    return entry


def _cmdline_is_agy(cmdline: Any) -> bool:
    tokens: list[str]
    if isinstance(cmdline, (list, tuple)):
        tokens = [str(part) for part in cmdline if part]
    elif isinstance(cmdline, str):
        try:
            tokens = shlex.split(cmdline)
        except ValueError:
            tokens = cmdline.split()
    else:
        return False
    for token in tokens:
        if _ENV_ASSIGN_RE.match(token) or token in _CMD_PREFIXES:
            continue
        return os.path.basename(token) == "agy"
    return False


def _window_runs_agy(window: Any) -> bool:
    if window is None or getattr(window, "destroyed", False):
        return False
    child = getattr(window, "child", None)
    if child is None:
        return False
    if _cmdline_is_agy(getattr(child, "cmdline", None)):
        return True
    for proc in getattr(child, "foreground_processes", ()) or ():
        if isinstance(proc, dict) and _cmdline_is_agy(proc.get("cmdline")):
            return True
    return False


def _get_themed_windows(boss: Any) -> dict[int, tuple[int, tuple[str, ...]]]:
    themed = getattr(boss, "_hyperagy_agy_themed_wins", None)
    if not isinstance(themed, dict):
        themed = {}
        boss._hyperagy_agy_themed_wins = themed
    return themed


def sync_agy_window_theme(
    boss: Any,
    window: Any,
    *,
    force_agy: bool | None = None,
    theme_path: Path | None = None,
) -> bool:
    """Apply or restore the scoped agy theme on a single Kitty window without affecting others."""
    if boss is None or window is None or getattr(window, "destroyed", False):
        return False
    win_id = getattr(window, "id", None)
    if not isinstance(win_id, int) or isinstance(win_id, bool):
        return False
    profile = getattr(getattr(window, "screen", None), "color_profile", None)
    if profile is None or patch_color_profiles is None:
        return False

    themed = _get_themed_windows(boss)
    is_agy = force_agy if force_agy is not None else _window_runs_agy(window)

    if is_agy:
        loaded = _load_agy_theme(theme_path)
        if loaded is None:
            return False
        mtime_ns, colors, tbc = loaded
        existing = themed.get(win_id)
        if existing is not None and existing[0] == mtime_ns:
            return False
        patch_color_profiles(colors, tbc, (profile,), False)
        refresh = getattr(window, "refresh", None)
        if callable(refresh):
            refresh()
        themed[win_id] = (mtime_ns, tuple(colors.keys()))
        return True

    if win_id not in themed:
        return False
    _mtime_ns, applied_keys = themed.pop(win_id)
    startup = getattr(boss, "color_settings_at_startup", None)
    if isinstance(startup, dict):
        restore_spec = {
            key: (None if value is None else int(value))
            for key, value in startup.items()
            if key in applied_keys
        }
        if restore_spec:
            patch_color_profiles(restore_spec, (), (profile,), False)
            refresh = getattr(window, "refresh", None)
            if callable(refresh):
                refresh()
    return True


def sync_all_agy_window_themes(
    boss: Any,
    *,
    theme_path: Path | None = None,
) -> int:
    """Sync per-window agy theme across all live Kitty windows and prune closed IDs."""
    if boss is None:
        return 0
    themed = _get_themed_windows(boss)
    live_ids: set[int] = set()
    updated = 0
    for window in getattr(boss, "all_windows", ()) or ():
        if window is None or getattr(window, "destroyed", False):
            continue
        win_id = getattr(window, "id", None)
        if isinstance(win_id, int) and not isinstance(win_id, bool):
            live_ids.add(win_id)
        if sync_agy_window_theme(boss, window, theme_path=theme_path):
            updated += 1
    for stale_id in [wid for wid in themed if wid not in live_ids]:
        themed.pop(stale_id, None)
    return updated


def on_focus_change(boss: Any, window: Any, data: dict[str, Any]) -> None:
    try:
        if data.get("focused") is True:
            kitty_pid = os.getpid()
            acknowledge_window_completion(kitty_pid, window.id)
            reap_stale_sessions()
            sync_tab_titles(boss, kitty_pid)
            sync_agy_window_theme(boss, window)
            maybe_refresh_window_statusline(boss, kitty_pid, window.id, force=True)
    except Exception:
        pass


def on_close(boss: Any, window: Any, data: dict[str, Any]) -> None:
    try:
        kitty_pid = os.getpid()
        win_id = window.id
        if boss is not None:
            sig_map = getattr(boss, "_hyperagy_bridge_last_sig_by_win", None)
            if isinstance(sig_map, dict):
                sig_map.pop(win_id, None)
            themed = getattr(boss, "_hyperagy_agy_themed_wins", None)
            if isinstance(themed, dict):
                themed.pop(win_id, None)
        cleanup_closed_window(kitty_pid, win_id)
        reap_stale_badges()
        reap_stale_effort()
        sync_tab_titles(boss, kitty_pid)
        _refresh_active_window_if_focused(boss, kitty_pid, force=False)
        if add_timer is not None:
            def _recheck(_timer_id: int | None = None) -> None:
                try:
                    cleanup_closed_window(kitty_pid, win_id)
                    reap_stale_badges()
                    reap_stale_effort()
                    sync_tab_titles(boss, kitty_pid)
                    _refresh_active_window_if_focused(boss, kitty_pid, force=False)
                except Exception:
                    pass

            add_timer(_recheck, _CLOSE_RECHECK_DELAY_S, False)
    except Exception:
        pass


def on_set_user_var(boss: Any, window: Any, data: dict[str, Any]) -> None:
    try:
        if data.get("key") == "hyperagy_title":
            sync_tab_titles(boss, os.getpid())
    except Exception:
        pass


def on_title_change(boss: Any, window: Any, data: dict[str, Any]) -> None:
    try:
        reap_stale_sessions()
        sync_tab_titles(boss, os.getpid())
        sync_agy_window_theme(boss, window)
    except Exception:
        pass


def on_cmd_startstop(boss: Any, window: Any, data: dict[str, Any]) -> None:
    try:
        if data.get("is_start") is True and _cmdline_is_agy(data.get("cmdline")):
            sync_agy_window_theme(boss, window, force_agy=True)
        elif data.get("is_start") is False:
            sync_agy_window_theme(boss, window)
    except Exception:
        pass


def on_load(boss: Any, data: dict[str, Any]) -> None:
    try:
        reap_stale_effort()
        sync_tab_titles(boss, os.getpid())
        sync_all_agy_window_themes(boss)
        if getattr(boss, "_hyperagy_bridge_timer_armed", False) or add_timer is None:
            return
        boss._hyperagy_bridge_timer_armed = True

        def _periodic_sweep(_timer_id: int | None = None) -> None:
            try:
                reap_stale_sessions()
                reap_stale_badges()
                reap_stale_effort()
                kitty_pid = os.getpid()
                sync_tab_titles(boss, kitty_pid)
                sync_all_agy_window_themes(boss)
                active = getattr(boss, "active_window", None)
                if (
                    active is not None
                    and not getattr(active, "destroyed", False)
                    and getattr(active, "is_focused", False) is True
                ):
                    acked = acknowledge_window_completion(kitty_pid, active.id)
                    maybe_refresh_window_statusline(boss, kitty_pid, active.id, force=(acked > 0))
            except Exception:
                pass

        add_timer(_periodic_sweep, _REAP_INTERVAL_S, True)
    except Exception:
        pass
