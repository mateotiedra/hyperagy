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
import signal
from typing import Any, Iterator

try:
    from kitty.fast_data_types import add_timer
except ImportError:  # pragma: no cover - allows importing outside Kitty in unit tests
    add_timer = None  # type: ignore[assignment]

SESSIONS_DIR = Path.home() / ".omp" / "agent" / "session-bridge"
BADGES_DIR = Path(
    os.environ.get("HYPERAGY_BADGES_DIR") or (Path.home() / ".cache" / "hyperagy" / "badges")
)
_REAP_INTERVAL_S = 2.0
_CLOSE_RECHECK_DELAY_S = 0.5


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


def on_focus_change(boss: Any, window: Any, data: dict[str, Any]) -> None:
    try:
        if data.get("focused") is True:
            kitty_pid = os.getpid()
            acknowledge_window_completion(kitty_pid, window.id)
            reap_stale_sessions()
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
        cleanup_closed_window(kitty_pid, win_id)
        reap_stale_badges()
        _refresh_active_window_if_focused(boss, kitty_pid, force=False)
        if add_timer is not None:
            def _recheck(_timer_id: int | None = None) -> None:
                try:
                    cleanup_closed_window(kitty_pid, win_id)
                    reap_stale_badges()
                    _refresh_active_window_if_focused(boss, kitty_pid, force=False)
                except Exception:
                    pass

            add_timer(_recheck, _CLOSE_RECHECK_DELAY_S, False)
    except Exception:
        pass


def on_load(boss: Any, data: dict[str, Any]) -> None:
    try:
        if getattr(boss, "_hyperagy_bridge_timer_armed", False) or add_timer is None:
            return
        boss._hyperagy_bridge_timer_armed = True

        def _periodic_sweep(_timer_id: int | None = None) -> None:
            try:
                reap_stale_sessions()
                reap_stale_badges()
                active = getattr(boss, "active_window", None)
                if (
                    active is not None
                    and not getattr(active, "destroyed", False)
                    and getattr(active, "is_focused", False) is True
                ):
                    kitty_pid = os.getpid()
                    acked = acknowledge_window_completion(kitty_pid, active.id)
                    maybe_refresh_window_statusline(boss, kitty_pid, active.id, force=(acked > 0))
            except Exception:
                pass

        add_timer(_periodic_sweep, _REAP_INTERVAL_S, True)
    except Exception:
        pass
