#!/usr/bin/env python3
"""
Persistent session pin store, conversation summary reader, and CLI helper for agy.

Stores pinned conversation IDs in ~/.gemini/antigravity-cli/session-pins.json
(matching omp's JSON-array + file-lock convention) and optionally mirrors pin state
to agy's ConversationService when ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN
are present.
"""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import sys
from typing import Any, Callable, Iterator, NamedTuple, Sequence, TypeVar
from urllib.error import HTTPError
from urllib.parse import unquote
import urllib.request
import uuid

T = TypeVar("T")

AGY_DIR = Path.home() / ".gemini" / "antigravity-cli"
DEFAULT_PINS_PATH = AGY_DIR / "session-pins.json"
DEFAULT_OMP_PINS_PATH = Path.home() / ".omp" / "agent" / "session-pins.json"
DEFAULT_DB_PATH = AGY_DIR / "conversation_summaries.db"
DEFAULT_ANNOTATIONS_DIR = AGY_DIR / "annotations"
DEFAULT_SESSIONS_DIR = Path.home() / ".omp" / "agent" / "session-bridge"

_TITLE_RE = re.compile(r'(?:^|\s)title:"((?:[^"\\]|\\.)*)"')
_ARCHIVED_RE = re.compile(r"(?:^|\s)archived:\s*true(?:\s|$)")
_PINNED_RE = re.compile(r"(?:^|\s)pinned:\s*true(?:\s|$)")


class ConversationSummary(NamedTuple):
    id: str
    title: str
    preview: str
    last_modified: str
    step_count: int
    workspace_paths: tuple[str, ...]
    pinned: bool = False


def get_pins_path(pins_path: Path | None = None) -> Path:
    if pins_path is not None:
        return pins_path
    override = os.environ.get("HYPERAGY_PINS_FILE")
    return Path(override) if override else DEFAULT_PINS_PATH


def get_omp_pins_path(pins_path: Path | None = None) -> Path:
    if pins_path is not None:
        return pins_path
    override = os.environ.get("HYPERAGY_OMP_PINS_FILE")
    return Path(override) if override else DEFAULT_OMP_PINS_PATH


def get_db_path(db_path: Path | None = None) -> Path:
    if db_path is not None:
        return db_path
    override = os.environ.get("HYPERAGY_SUMMARIES_DB")
    return Path(override) if override else DEFAULT_DB_PATH


def get_annotations_dir(annotations_dir: Path | None = None) -> Path:
    if annotations_dir is not None:
        return annotations_dir
    override = os.environ.get("HYPERAGY_ANNOTATIONS_DIR")
    return Path(override) if override else DEFAULT_ANNOTATIONS_DIR


def get_sessions_dir(sessions_dir: Path | None = None) -> Path:
    if sessions_dir is not None:
        return sessions_dir
    override = os.environ.get("HYPERAGY_SESSIONS_DIR")
    return Path(override) if override else DEFAULT_SESSIONS_DIR


@contextmanager
def _lock_pins_file(target: Path) -> Iterator[None]:
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = Path(f"{target}.lock")
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _write_pins_atomic(target: Path, ids: list[str]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f"{target.name}.{os.getpid()}.{uuid.uuid4()}.tmp")
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(ids, indent="\t"))
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        os.replace(tmp_path, target)
    finally:
        tmp_path.unlink(missing_ok=True)


def _read_pins_unlocked(target: Path) -> list[str]:
    try:
        raw = target.read_text(encoding="utf-8")
        data = json.loads(raw)
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    seen: set[str] = set()
    result: list[str] = []
    for item in data:
        if isinstance(item, str):
            cleaned = item.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                result.append(cleaned)
    return result


def load_pinned_ids(pins_path: Path | None = None) -> list[str]:
    """Return deduplicated pinned conversation IDs preserving stored order."""
    return _read_pins_unlocked(get_pins_path(pins_path))


def load_pinned_set(pins_path: Path | None = None) -> set[str]:
    """Return the set of pinned conversation IDs."""
    return set(load_pinned_ids(pins_path))


def load_all_pinned_set(
    agy_pins_path: Path | None = None,
    omp_pins_path: Path | None = None,
) -> set[str]:
    """Return the union of agy and omp pinned session IDs."""
    agy_ids = _read_pins_unlocked(get_pins_path(agy_pins_path))
    omp_ids = _read_pins_unlocked(get_omp_pins_path(omp_pins_path))
    return set(agy_ids) | set(omp_ids)


def is_pinned(conv_id: str, pins_path: Path | None = None) -> bool:
    cid = conv_id.strip()
    if not cid:
        return False
    return cid in load_pinned_set(pins_path)


def _mutate_pins(
    conv_id: str,
    should_pin: Callable[[bool], bool],
    pins_path: Path | None = None,
) -> bool:
    """Update pin state atomically under lock; returns whether `conv_id` was previously pinned."""
    cid = conv_id.strip()
    if not cid:
        return False
    target = get_pins_path(pins_path)
    with _lock_pins_file(target):
        current = _read_pins_unlocked(target)
        was_pinned = cid in current
        want_pinned = should_pin(was_pinned)
        if want_pinned and not was_pinned:
            updated = [*current, cid]
            _write_pins_atomic(target, updated)
        elif not want_pinned and was_pinned:
            updated = [item for item in current if item != cid]
            _write_pins_atomic(target, updated)
        return was_pinned


def toggle_pin(conv_id: str, pins_path: Path | None = None) -> bool:
    """Toggle pin state for `conv_id`; returns the new pinned state."""
    cid = conv_id.strip()
    if not cid:
        return False
    was_pinned = _mutate_pins(cid, lambda prev: not prev, pins_path)
    return not was_pinned


def set_pinned(conv_id: str, pinned: bool, pins_path: Path | None = None) -> bool:
    """Set pin state for `conv_id`; returns True iff the state changed."""
    cid = conv_id.strip()
    if not cid:
        return False
    was_pinned = _mutate_pins(cid, lambda _prev: bool(pinned), pins_path)
    return was_pinned != bool(pinned)


def unpin(conv_id: str, pins_path: Path | None = None) -> bool:
    """Remove `conv_id` from pinned sessions; returns True if it was pinned."""
    cid = conv_id.strip()
    if not cid:
        return False
    return _mutate_pins(cid, lambda _prev: False, pins_path)


def sort_pinned_first(
    items: Sequence[T],
    id_fn: Callable[[T], str],
    pinned_ids: set[str],
) -> list[T]:
    """Stable partition placing pinned items before unpinned items."""
    if not pinned_ids or not items:
        return list(items)
    pinned_items: list[T] = []
    other_items: list[T] = []
    for item in items:
        if id_fn(item) in pinned_ids:
            pinned_items.append(item)
        else:
            other_items.append(item)
    if not pinned_items:
        return list(items)
    return [*pinned_items, *other_items]


def sync_agy_annotation_pin(
    conv_id: str,
    pinned: bool,
    *,
    timeout: float = 0.5,
) -> bool:
    """Best-effort sync of `annotations.pinned` to agy's local ConversationService."""
    cid = conv_id.strip()
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not (cid and addr and token):
        return False

    url = f"http://{addr}/product.v1.ConversationService/UpdateConversation"
    body = json.dumps(
        {"conversationId": cid, "annotations": {"pinned": bool(pinned)}}
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": token,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= int(getattr(resp, "status", 200)) < 300
    except HTTPError as err:
        try:
            err.close()
        except Exception:
            pass
        return False
    except Exception:
        return False


def _decode_pbtxt_string(raw: str) -> str:
    """Decode standard protobuf text-format string escapes safely."""
    out: list[str] = []
    i = 0
    n = len(raw)
    simple = {
        "n": "\n",
        "r": "\r",
        "t": "\t",
        "\\": "\\",
        '"': '"',
        "'": "'",
        "a": "\a",
        "b": "\b",
        "f": "\f",
        "v": "\v",
    }
    while i < n:
        ch = raw[i]
        if ch != "\\" or i + 1 >= n:
            out.append(ch)
            i += 1
            continue
        nxt = raw[i + 1]
        if nxt in simple:
            out.append(simple[nxt])
            i += 2
        elif nxt == "x" and i + 3 < n:
            hex_part = raw[i + 2 : i + 4]
            try:
                out.append(chr(int(hex_part, 16)))
                i += 4
            except ValueError:
                out.append(nxt)
                i += 2
        elif nxt == "u" and i + 5 < n:
            hex_part = raw[i + 2 : i + 6]
            try:
                out.append(chr(int(hex_part, 16)))
                i += 6
            except ValueError:
                out.append(nxt)
                i += 2
        elif nxt in "01234567":
            oct_digits = nxt
            j = i + 2
            while j < min(n, i + 4) and raw[j] in "01234567":
                oct_digits += raw[j]
                j += 1
            out.append(chr(int(oct_digits, 8)))
            i = j
        else:
            out.append(nxt)
            i += 2
    return "".join(out)


def read_annotations(annotations_dir: Path | None = None) -> dict[str, dict[str, Any]]:
    """Read `*.pbtxt` conversation annotations keyed by conversation ID."""
    base = get_annotations_dir(annotations_dir)
    if not base.is_dir():
        return {}
    out: dict[str, dict[str, Any]] = {}
    try:
        entries = list(base.glob("*.pbtxt"))
    except Exception:
        return {}
    for path in entries:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        title = ""
        m = _TITLE_RE.search(text)
        if m:
            title = _decode_pbtxt_string(m.group(1)).strip()
        archived = bool(_ARCHIVED_RE.search(text))
        pinned = bool(_PINNED_RE.search(text))
        out[path.stem] = {
            "title": title,
            "archived": archived,
            "pinned": pinned,
        }
    return out


def _parse_workspace_uris(raw_uris: Any) -> tuple[str, ...]:
    if not isinstance(raw_uris, str) or not raw_uris.strip():
        return ()
    try:
        parsed = json.loads(raw_uris)
    except Exception:
        return ()
    if not isinstance(parsed, list):
        return ()
    paths: list[str] = []
    for uri in parsed:
        if not isinstance(uri, str) or not uri.strip():
            continue
        p = uri.strip()
        if p.startswith("file://"):
            p = unquote(p[len("file://") :])
        norm = os.path.normpath(p)
        if norm not in paths:
            paths.append(norm)
    return tuple(paths)


def _matches_workspace(workspace_paths: tuple[str, ...], real_cwd: str) -> bool:
    for wp in workspace_paths:
        try:
            real_wp = os.path.realpath(wp)
        except OSError:
            real_wp = os.path.normpath(wp)
        if real_cwd == real_wp or real_cwd.startswith(real_wp + os.sep):
            return True
    return False


def _first_non_empty_line(text: str) -> str:
    for line in text.splitlines():
        stripped = " ".join(line.split()).strip()
        if stripped:
            return stripped
    return ""


def list_conversations(
    *,
    cwd: str | None = None,
    all_workspaces: bool = False,
    include_archived: bool = False,
    db_path: Path | None = None,
    pins_path: Path | None = None,
    annotations_dir: Path | None = None,
) -> list[ConversationSummary]:
    """List top-level agy conversations sorted pinned-first, then most recent first."""
    target_db = get_db_path(db_path)
    if not target_db.is_file():
        return []

    annotations = read_annotations(annotations_dir)
    pinned_set = load_pinned_set(pins_path)
    real_cwd = ""
    if not all_workspaces and cwd:
        try:
            real_cwd = os.path.realpath(cwd)
        except OSError:
            real_cwd = os.path.normpath(cwd)

    rows: list[tuple[Any, ...]] = []
    try:
        conn = sqlite3.connect(f"file:{target_db}?mode=ro", uri=True, timeout=1.0)
        try:
            rows = conn.execute(
                """
                SELECT conversation_id, title, preview, step_count, last_modified_time, workspace_uris
                FROM conversation_summaries
                WHERE (parent_conversation_id = '' OR parent_conversation_id IS NULL)
                  AND COALESCE(nesting_depth, 0) = 0
                ORDER BY last_modified_time DESC
                """
            ).fetchall()
        finally:
            conn.close()
    except Exception:
        return []

    items: list[ConversationSummary] = []
    for row in rows:
        cid = str(row[0] or "").strip()
        if not cid:
            continue
        ann = annotations.get(cid, {})
        if not include_archived and ann.get("archived"):
            continue
        ws_paths = _parse_workspace_uris(row[5])
        if real_cwd and not _matches_workspace(ws_paths, real_cwd):
            continue

        db_title = " ".join(str(row[1] or "").split()).strip()
        preview = str(row[2] or "").strip()
        display_title = (
            ann.get("title")
            or db_title
            or _first_non_empty_line(preview)
            or cid[:8]
        )
        try:
            step_count = int(row[3] or 0)
        except (TypeError, ValueError):
            step_count = 0
        last_modified = str(row[4] or "")
        items.append(
            ConversationSummary(
                id=cid,
                title=display_title,
                preview=preview,
                last_modified=last_modified,
                step_count=step_count,
                workspace_paths=ws_paths,
                pinned=(cid in pinned_set),
            )
        )

    return sort_pinned_first(items, lambda item: item.id, pinned_set)


def resolve_conversation_id(
    query: str,
    *,
    db_path: Path | None = None,
    pins_path: Path | None = None,
) -> tuple[str | None, str | None]:
    """Resolve an exact or unique prefix conversation ID."""
    q = query.strip()
    if not q:
        return None, "Empty session ID."

    candidates: list[str] = []
    seen: set[str] = set()

    target_db = get_db_path(db_path)
    if target_db.is_file():
        try:
            conn = sqlite3.connect(f"file:{target_db}?mode=ro", uri=True, timeout=1.0)
            try:
                rows = conn.execute(
                    """
                    SELECT conversation_id
                    FROM conversation_summaries
                    WHERE (parent_conversation_id = '' OR parent_conversation_id IS NULL)
                      AND COALESCE(nesting_depth, 0) = 0
                    ORDER BY last_modified_time DESC
                    """
                ).fetchall()
                for row in rows:
                    cid = str(row[0] or "").strip()
                    if cid and cid not in seen:
                        seen.add(cid)
                        candidates.append(cid)
            finally:
                conn.close()
        except Exception:
            pass

    for cid in load_pinned_ids(pins_path):
        if cid not in seen:
            seen.add(cid)
            candidates.append(cid)

    q_lower = q.lower()
    for cid in candidates:
        if cid.lower() == q_lower:
            return cid, None

    matches = [cid for cid in candidates if cid.lower().startswith(q_lower)]
    if len(matches) == 1:
        return matches[0], None
    if len(matches) > 1:
        return None, f'Session ID prefix "{q}" is ambiguous ({len(matches)} matches).'
    return None, f'Session "{q}" not found.'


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


def find_agy_conversation_for_pid(
    agy_pid: int,
    sessions_dir: Path | None = None,
) -> str:
    """Look up the active `agyConversationId` from session-bridge for `agy_pid`."""
    if agy_pid <= 1:
        return ""
    base = get_sessions_dir(sessions_dir)
    state_path = base / f"{agy_pid}.json"
    if not state_path.is_file():
        return ""
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        return ""
    if not isinstance(data, dict) or data.get("pid") != agy_pid:
        return ""
    stored_start = data.get("startTime")
    if stored_start is not None:
        info = read_proc_info(agy_pid)
        if info is None or info[3] != stored_start:
            return ""
    return str(data.get("agyConversationId") or "").strip()


def find_existing_bridge_for_window(
    sock: str,
    win_id: int,
    sessions_dir: Path | None = None,
) -> tuple[int, int | None] | None:
    """Fallback when reparented: match an existing live bridge file for this Kitty pane."""
    base = get_sessions_dir(sessions_dir)
    if not base.exists():
        return None
    best: tuple[str, int, int | None] | None = None
    for p in base.glob("*.json"):
        try:
            pid = int(p.stem)
        except ValueError:
            continue
        info = read_proc_info(pid)
        if info is None or info[1] in ("Z", "X"):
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
        if stored_start is not None and info[3] != stored_start:
            continue
        updated = str(data.get("updatedAt") or "")
        if best is None or updated > best[0]:
            best = (updated, pid, stored_start if isinstance(stored_start, int) else None)
    return (best[1], best[2]) if best is not None else None


def _resolve_target_from_cli(raw_id: str | None) -> tuple[str | None, str | None]:
    candidate = (raw_id or os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or "").strip()
    if not candidate:
        return None, "No conversation ID provided and ANTIGRAVITY_CONVERSATION_ID is unset."
    if raw_id and raw_id.strip():
        return resolve_conversation_id(raw_id)
    return candidate, None


def _nudge_enclosing_agy() -> None:
    proc = find_agy_process()
    if proc is None:
        wid = os.environ.get("KITTY_WINDOW_ID")
        sock = os.environ.get("KITTY_LISTEN_ON")
        if wid and sock:
            try:
                proc = find_existing_bridge_for_window(sock, int(wid))
            except ValueError:
                proc = None
    if proc is not None:
        nudge_agy_statusline(proc[0])


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print("Usage: session_pins.py <toggle|pin|unpin|status|list> [conversation_id]")
        return 0

    cmd = args[0].lower()
    raw_id = args[1] if len(args) > 1 else None

    if cmd == "list":
        for cid in load_pinned_ids():
            print(cid)
        return 0

    target_id, err = _resolve_target_from_cli(raw_id)
    if err or not target_id:
        print(err or "Session not found.", file=sys.stderr)
        return 1

    if cmd == "status":
        print("pinned" if is_pinned(target_id) else "unpinned")
        return 0

    if cmd == "toggle":
        now_pinned = toggle_pin(target_id)
        sync_agy_annotation_pin(target_id, now_pinned)
        _nudge_enclosing_agy()
        print(
            "Session pinned to the top of the resume list."
            if now_pinned
            else "Session unpinned."
        )
        return 0

    if cmd == "pin":
        changed = set_pinned(target_id, True)
        sync_agy_annotation_pin(target_id, True)
        _nudge_enclosing_agy()
        print(
            "Session pinned to the top of the resume list."
            if changed
            else "Session is already pinned."
        )
        return 0

    if cmd == "unpin":
        was_pinned = unpin(target_id)
        if was_pinned:
            sync_agy_annotation_pin(target_id, False)
            _nudge_enclosing_agy()
        print("Session unpinned." if was_pinned else "Session is not pinned.")
        return 0

    print(f"Unknown command: {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
