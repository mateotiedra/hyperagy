"""Kitty overlay worktree picker and branch launcher for agy."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
from typing import Any, Callable, NamedTuple, Sequence
import unicodedata

from kittens.tui.handler import result_handler

SESSIONS_DIR = Path.home() / ".omp" / "agent" / "session-bridge"
COMMAND_TIMEOUT_S = 10.0
NETWORK_COMMAND_TIMEOUT_S = 60.0

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

_C_LABEL = "\033[38;2;200;190;208m"
_C_TITLE = "\033[1;38;2;216;163;188m"
_C_ACTIVE = "\033[1;38;2;216;143;176m"
_C_MAUVE = "\033[38;2;184;160;216m"
_C_DIM = "\033[38;2;125;107;132m"
_C_GREEN = "\033[38;2;165;194;176m"
_C_ERROR = "\033[1;38;2;235;120;145m"
_RESET = "\033[0m"


class WorktreeError(Exception):
    """User-facing error raised by worktree discovery, sync, or switching."""


class Worktree(NamedTuple):
    path: str
    branch: str | None = None


class BaseOption(NamedTuple):
    kind: str  # "current" | "main" | "other"
    label: str
    ref: str  # git ref to resolve ("" for "other")


GitRunner = Callable[[Sequence[str]], str]


def parse_worktree_porcelain(output: str) -> list[Worktree]:
    """Parse `git worktree list --porcelain` output without invoking Git."""
    worktrees: list[Worktree] = []
    current_path: str | None = None
    current_branch: str | None = None

    for line in output.splitlines():
        if line.startswith("worktree "):
            if current_path is not None:
                worktrees.append(Worktree(path=current_path, branch=current_branch))
            current_path = line[len("worktree ") :]
            current_branch = None
        elif current_path is not None and line.startswith("branch "):
            current_branch = line[len("branch ") :]
        elif line == "" and current_path is not None:
            worktrees.append(Worktree(path=current_path, branch=current_branch))
            current_path = None
            current_branch = None

    if current_path is not None:
        worktrees.append(Worktree(path=current_path, branch=current_branch))
    return worktrees


def select_sibling_worktrees(
    worktrees: Sequence[Worktree],
    _current_path: str,
    is_dir: Callable[[str], bool] = os.path.isdir,
) -> list[Worktree]:
    """Keep existing worktree directories, including the current top-level directory."""
    return [wt for wt in worktrees if is_dir(wt.path)]


def worktree_label(worktree: Worktree, current_path: str | None = None) -> str:
    """Format a worktree entry with directory name, branch, and `(current)` marker."""
    cleaned = worktree.path.rstrip(os.sep) or worktree.path
    name = os.path.basename(cleaned) or worktree.path
    branch = worktree.branch or "(detached)"
    is_current = bool(
        current_path and os.path.abspath(worktree.path) == os.path.abspath(current_path)
    )
    suffix = " (current)" if is_current else ""
    return f"{name} — {branch}{suffix}"


def is_worktree_occupied(worktree_path: str, session_cwds: Sequence[str]) -> bool:
    """Return True if any session cwd equals or sits inside `worktree_path`."""
    root = os.path.abspath(worktree_path)
    for cwd in session_cwds:
        if not cwd:
            continue
        target = os.path.abspath(cwd)
        rel = os.path.relpath(target, root)
        if rel == "." or (
            rel != ".."
            and not rel.startswith(f"..{os.sep}")
            and not os.path.isabs(rel)
        ):
            return True
    return False


def worktree_status_label(
    worktree: Worktree, current_path: str, occupied: bool
) -> str:
    """Prefix a worktree label with live session occupancy status."""
    status = "🔴 Active" if occupied else "🟢 Available"
    return f"{status} — {worktree_label(worktree, current_path)}"


def unique_labels(labels: Sequence[str]) -> list[str]:
    """Deduplicate identical display labels by appending ` (2)`, ` (3)`, ..."""
    used: set[str] = set()
    result: list[str] = []
    for label in labels:
        candidate = label
        suffix = 2
        while candidate in used:
            candidate = f"{label} ({suffix})"
            suffix += 1
        used.add(candidate)
        result.append(candidate)
    return result


def default_selection_index(occupied_flags: Sequence[bool]) -> int:
    """Preselect the first unoccupied worktree if available, otherwise index 0."""
    for idx, occupied in enumerate(occupied_flags):
        if not occupied:
            return idx
    return 0


def classify_main_sync(left_count: int, right_count: int) -> str:
    """Classify local main vs origin/main divergence from `rev-list --count`."""
    if left_count == 0 and right_count == 0:
        return "equal"
    if left_count == 0:
        return "local-behind"
    if right_count == 0:
        return "local-ahead"
    return "diverged"


def sync_main(
    repository_path: str,
    worktrees: Sequence[Worktree],
    run: GitRunner,
    on_status: Callable[[str], None] | None = None,
) -> str:
    """Synchronize local `main` and `origin/main`, returning the verified commit SHA."""
    if on_status:
        on_status("Fetching origin/main...")
    try:
        run(
            [
                "-C",
                repository_path,
                "fetch",
                "origin",
                "+refs/heads/main:refs/remotes/origin/main",
            ]
        )
    except Exception as exc:
        raise WorktreeError("Could not fetch origin/main.") from exc

    try:
        heads_out = run(
            [
                "-C",
                repository_path,
                "rev-parse",
                "refs/heads/main^{commit}",
                "refs/remotes/origin/main^{commit}",
            ]
        ).strip()
        heads = heads_out.split()
        counts_out = run(
            [
                "-C",
                repository_path,
                "rev-list",
                "--left-right",
                "--count",
                "refs/heads/main...refs/remotes/origin/main",
            ]
        ).strip()
        counts = counts_out.split()
        if len(heads) < 2 or len(counts) < 2:
            raise ValueError("Missing rev-parse or rev-list output")
        local_head, remote_head = heads[0], heads[1]
        left_count, right_count = int(counts[0]), int(counts[1])
    except Exception as exc:
        raise WorktreeError("Could not compare local main with origin/main.") from exc

    state = classify_main_sync(left_count, right_count)
    if state == "diverged":
        raise WorktreeError("Local main and origin/main have diverged.")

    if state == "local-behind":
        main_worktree = next(
            (wt for wt in worktrees if wt.branch == "refs/heads/main"), None
        )
        if main_worktree is not None:
            try:
                status = run(["-C", main_worktree.path, "status", "--porcelain"])
            except Exception as exc:
                raise WorktreeError("Could not inspect the main worktree.") from exc
            if status.strip():
                raise WorktreeError("Main worktree has uncommitted changes.")
            if on_status:
                on_status("Fast-forwarding local main...")
            try:
                run(
                    [
                        "-C",
                        main_worktree.path,
                        "merge",
                        "--ff-only",
                        "refs/remotes/origin/main",
                    ]
                )
            except Exception as exc:
                raise WorktreeError("Could not fast-forward local main.") from exc
        else:
            if on_status:
                on_status("Fast-forwarding local main...")
            try:
                run(
                    [
                        "-C",
                        repository_path,
                        "update-ref",
                        "refs/heads/main",
                        remote_head,
                        local_head,
                    ]
                )
            except Exception as exc:
                raise WorktreeError("Could not fast-forward local main.") from exc
    elif state == "local-ahead":
        if on_status:
            on_status("Pushing local main to origin/main...")
        try:
            run(
                [
                    "-C",
                    repository_path,
                    "push",
                    "origin",
                    "refs/heads/main:refs/heads/main",
                ]
            )
        except Exception as exc:
            raise WorktreeError("Could not push local main to origin/main.") from exc

    try:
        verified = run(
            [
                "-C",
                repository_path,
                "rev-parse",
                "refs/heads/main^{commit}",
                "refs/remotes/origin/main^{commit}",
            ]
        ).strip().split()
        if len(verified) < 2 or not verified[0] or verified[0] != verified[1]:
            raise ValueError("Main SHA mismatch")
        return verified[0]
    except Exception as exc:
        raise WorktreeError("Main synchronization could not be verified.") from exc


def strip_branch_prefix(branch: str | None) -> str:
    """Strip `refs/heads/` prefix from a git branch ref, or return `""` for None."""
    if not branch:
        return ""
    prefix = "refs/heads/"
    return branch[len(prefix) :] if branch.startswith(prefix) else branch


def build_base_options(
    current_worktree: Worktree | None, head_short_sha: str = ""
) -> list[BaseOption]:
    """Build selectable base-branch options with Current branch preselected first."""
    cur_branch = strip_branch_prefix(current_worktree.branch) if current_worktree else ""
    if cur_branch == "main":
        return [
            BaseOption(
                "main",
                "Current branch (main) — sync with origin/main",
                "refs/heads/main",
            ),
            BaseOption("other", "Other branch...", ""),
        ]
    if cur_branch:
        return [
            BaseOption(
                "current",
                f"Current branch ({cur_branch})",
                f"refs/heads/{cur_branch}",
            ),
            BaseOption("main", "main — sync with origin/main", "refs/heads/main"),
            BaseOption("other", "Other branch...", ""),
        ]
    sha_suffix = f" ({head_short_sha})" if head_short_sha else ""
    return [
        BaseOption("current", f"Current HEAD{sha_suffix}", "HEAD"),
        BaseOption("main", "main — sync with origin/main", "refs/heads/main"),
        BaseOption("other", "Other branch...", ""),
    ]


def filter_branches(branches: Sequence[str], query: str) -> list[str]:
    """Filter branches by case-insensitive whitespace-separated substring tokens."""
    tokens = query.strip().lower().split()
    if not tokens:
        return list(branches)
    return [b for b in branches if all(tok in b.lower() for tok in tokens)]


def build_create_branch_args(
    target_path: str, branch_name: str, start_point: str
) -> list[str]:
    """Build literal git argv to create and switch to `branch_name` at `start_point`."""
    return ["-C", target_path, "switch", "-c", branch_name, start_point]


def build_kitty_launch_args(
    target_path: str,
    path_env: str,
    agy_bin: str = "agy",
    source_window_id: int | None = None,
) -> list[str]:
    """Build literal `boss.launch` arguments to open `agy` in a new Kitty tab."""
    args = ["--type=tab"]
    if source_window_id is not None:
        args.append(f"--source-window=id:{source_window_id}")
    args.extend([f"--cwd={target_path}", f"--env=PATH={path_env}", "--", agy_bin])
    return args


def run_git(args: Sequence[str], timeout_s: float | None = None) -> str:
    """Execute `git` with literal args without invoking a shell."""
    if timeout_s is None:
        is_network = "fetch" in args or "push" in args
        timeout_s = NETWORK_COMMAND_TIMEOUT_S if is_network else COMMAND_TIMEOUT_S
    try:
        proc = subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise WorktreeError("git timed out.") from exc
    except OSError as exc:
        raise WorktreeError(str(exc)) from exc
    if proc.returncode != 0:
        msg = proc.stderr.strip() or f"git exited with code {proc.returncode}."
        raise WorktreeError(msg)
    return proc.stdout


def list_available_branches(
    repository_path: str, run: GitRunner = run_git
) -> list[str]:
    """List local and origin branches sorted by most recent committer date."""
    try:
        out = run(
            [
                "-C",
                repository_path,
                "for-each-ref",
                "--sort=-committerdate",
                "--format=%(refname:short)",
                "refs/heads",
                "refs/remotes/origin",
            ]
        )
    except Exception as exc:
        raise WorktreeError("Could not list branches.") from exc

    seen: set[str] = set()
    branches: list[str] = []
    for raw in out.splitlines():
        name = raw.strip()
        if not name or name in ("origin", "origin/HEAD") or name in seen:
            continue
        seen.add(name)
        branches.append(name)
    return branches


def resolve_base_commit(
    repository_path: str,
    base_ref: str,
    run: GitRunner = run_git,
    on_status: Callable[[str], None] | None = None,
) -> str:
    """Resolve `base_ref` to a commit SHA without network calls."""
    display_ref = strip_branch_prefix(base_ref) or base_ref
    if on_status:
        on_status(f"Resolving {display_ref}...")
    try:
        sha = run(["-C", repository_path, "rev-parse", f"{base_ref}^{{commit}}"]).strip()
    except Exception as exc:
        raise WorktreeError(f"Could not resolve base branch: {display_ref}") from exc
    if not sha:
        raise WorktreeError(f"Could not resolve base branch: {display_ref}")
    return sha


def _read_proc_stat(pid: int) -> tuple[str, int] | None:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        close_p = raw.rfind(")")
        if close_p < 0:
            return None
        fields = raw[close_p + 2 :].split()
        return fields[0], int(fields[19])
    except Exception:
        return None


def _is_pid_live(pid: int, stored_start: Any = None) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except Exception:
        return False
    stat_info = _read_proc_stat(pid)
    if stat_info is not None:
        state, start_time = stat_info
        if state in ("Z", "X"):
            return False
        if stored_start is not None and start_time != stored_start:
            return False
    return True


def read_live_session_cwds(sessions_dir: Path | None = None) -> list[str]:
    """Read working directories of live `agy`/`omp` sessions from session-bridge."""
    base_dir = sessions_dir or SESSIONS_DIR
    if not base_dir.exists():
        return []
    cwds: list[str] = []
    for p in base_dir.glob("*.json"):
        try:
            pid = int(p.stem)
        except ValueError:
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict) or data.get("pid") != pid:
            continue
        if not _is_pid_live(pid, data.get("startTime")):
            continue
        cwd = data.get("cwd")
        if isinstance(cwd, str) and cwd:
            cwds.append(cwd)
    return cwds


def discover_worktrees(
    cwd: str,
    run: GitRunner = run_git,
    is_dir: Callable[[str], bool] = os.path.isdir,
    sessions_dir: Path | None = None,
) -> tuple[str, list[Worktree], list[bool], list[str]]:
    """Discover existing worktrees, occupancy flags, and deduplicated status labels."""
    if not cwd:
        raise WorktreeError("Current directory is not in a Git worktree.")
    try:
        current_path = run(["-C", cwd, "rev-parse", "--show-toplevel"]).strip()
    except Exception as exc:
        raise WorktreeError("Current directory is not in a Git worktree.") from exc
    if not current_path:
        raise WorktreeError("Current directory is not in a Git worktree.")

    try:
        porcelain = run(["-C", current_path, "worktree", "list", "--porcelain"])
    except Exception as exc:
        raise WorktreeError("Could not list Git worktrees.") from exc

    worktrees = select_sibling_worktrees(
        parse_worktree_porcelain(porcelain), current_path, is_dir
    )
    if not worktrees:
        raise WorktreeError("No Git worktrees found.")

    session_cwds = [current_path]
    try:
        session_cwds.extend(read_live_session_cwds(sessions_dir))
    except Exception:
        pass

    occupied_flags = [
        is_worktree_occupied(wt.path, session_cwds) for wt in worktrees
    ]
    labels = unique_labels(
        [
            worktree_status_label(wt, current_path, occ)
            for wt, occ in zip(worktrees, occupied_flags)
        ]
    )
    return current_path, worktrees, occupied_flags, labels


def validate_branch_name(branch_input: str, run: GitRunner = run_git) -> str:
    """Validate and return a trimmed branch name using `git check-ref-format`."""
    branch_name = branch_input.strip()
    if not branch_name:
        raise WorktreeError("Branch name cannot be empty.")
    try:
        run(["check-ref-format", "--branch", branch_name])
    except Exception as exc:
        raise WorktreeError(f"Invalid branch name: {branch_name}") from exc
    return branch_name


def execute_worktree_switch(
    current_path: str,
    worktrees: Sequence[Worktree],
    target: Worktree,
    branch_input: str,
    path_env: str,
    *,
    base_ref: str | None = None,
    sync_base: bool = True,
    run: GitRunner = run_git,
    which: Callable[..., str | None] = shutil.which,
    on_status: Callable[[str], None] | None = None,
) -> dict[str, str]:
    """Validate cleanliness, resolve/sync base commit, create branch, and return action."""
    branch_name = validate_branch_name(branch_input, run=run)

    if on_status:
        on_status("Inspecting target worktree...")
    try:
        status = run(["-C", target.path, "status", "--porcelain"])
    except Exception as exc:
        raise WorktreeError("Could not inspect the selected worktree.") from exc
    if status.strip():
        raise WorktreeError("Selected worktree has uncommitted changes.")

    is_current = os.path.abspath(target.path) == os.path.abspath(current_path)
    agy_bin = "agy"
    if not is_current:
        if not path_env:
            raise WorktreeError("PATH is unavailable; cannot start agy.")
        resolved_bin = which("agy", path=path_env)
        if not resolved_bin:
            raise WorktreeError("agy binary not found in PATH.")
        agy_bin = resolved_bin

    if sync_base:
        start_point = sync_main(current_path, worktrees, run, on_status=on_status)
    else:
        start_point = resolve_base_commit(
            current_path, base_ref or "HEAD", run=run, on_status=on_status
        )

    if on_status:
        on_status(f"Creating branch {branch_name}...")
    try:
        run(build_create_branch_args(target.path, branch_name, start_point))
    except Exception as exc:
        raise WorktreeError(f"Could not create branch: {branch_name}") from exc

    if is_current:
        return {"action": "switched", "cwd": target.path, "branch": branch_name}
    return {
        "action": "launch",
        "cwd": target.path,
        "branch": branch_name,
        "path_env": path_env,
        "agy_bin": agy_bin,
    }


def visible_len(text: str) -> int:
    """Compute terminal display width ignoring ANSI escapes and accounting for wide chars."""
    clean = _ANSI_RE.sub("", text)
    width = 0
    for ch in clean:
        if unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def truncate_display(text: str, max_cols: int) -> str:
    """Truncate plain text to at most `max_cols` terminal cells."""
    if max_cols <= 0:
        return ""
    if visible_len(text) <= max_cols:
        return text
    if max_cols == 1:
        return "…"
    out: list[str] = []
    width = 0
    for ch in text:
        if unicodedata.combining(ch):
            out.append(ch)
            continue
        cw = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if width + cw > max_cols - 1:
            break
        out.append(ch)
        width += cw
    return "".join(out) + "…"


def _render_input_line(
    label: str,
    text: str,
    cursor_pos: int,
    placeholder: str,
    *,
    ansi: bool,
    col_limit: int,
) -> str:
    """Render a prompt input line with cursor block or dim placeholder."""
    if text:
        pos = max(0, min(len(text), cursor_pos))
        before = text[:pos]
        at_cursor = text[pos : pos + 1] or " "
        after = text[pos + 1 :]
        if ansi:
            line = (
                f"{_C_ACTIVE}{label} ❯ {_RESET}"
                f"{_C_LABEL}{before}\033[7m{at_cursor}\033[27m{after}{_RESET}"
            )
        else:
            line = f"{label} ❯ {before}[{at_cursor}]{after}"
    else:
        if ansi:
            line = f"{_C_ACTIVE}{label} ❯ {_RESET}{_C_DIM}{placeholder}{_RESET}"
        else:
            line = f"{label} ❯ {placeholder}"
    return line if ansi else truncate_display(line, col_limit)


def render_worktree_panel(
    *,
    phase: str,
    labels: Sequence[str],
    selected_idx: int,
    base_options: Sequence[str] = (),
    base_selected_idx: int = 0,
    base_label: str = "",
    other_branches: Sequence[str] = (),
    other_selected_idx: int = 0,
    other_query: str = "",
    other_cursor_pos: int = 0,
    branch_text: str = "",
    cursor_pos: int = 0,
    inline_error: str = "",
    status_text: str = "",
    message_text: str = "",
    message_kind: str = "info",
    max_cols: int = 80,
    max_rows: int = 24,
    ansi: bool = True,
) -> list[str]:
    """Render lines for the Dark-Sakura worktree overlay."""
    col_limit = max(20, max_cols)
    lines: list[str] = []

    def style(prefix: str, text: str) -> str:
        return f"{prefix}{text}{_RESET}" if ansi else text

    if phase == "select":
        lines.append(style(_C_TITLE, truncate_display("Open agy in worktree", col_limit)))
        lines.append("")
        for idx, label in enumerate(labels):
            marker = "▸ " if idx == selected_idx else "  "
            row_plain = truncate_display(f"{marker}{label}", col_limit)
            lines.append(style(_C_ACTIVE if idx == selected_idx else _C_LABEL, row_plain))
        lines.append("")
        lines.append(
            style(
                _C_DIM,
                truncate_display("↑/↓ select · Enter continue · Esc cancel", col_limit),
            )
        )
        return lines

    chosen_label = labels[selected_idx] if 0 <= selected_idx < len(labels) else ""

    if phase == "base":
        lines.append(style(_C_TITLE, truncate_display("Choose base branch", col_limit)))
        if chosen_label:
            lines.append(
                style(_C_MAUVE, truncate_display(f"Target: {chosen_label}", col_limit))
            )
        lines.append("")
        for idx, option_label in enumerate(base_options):
            marker = "▸ " if idx == base_selected_idx else "  "
            row_plain = truncate_display(f"{marker}{option_label}", col_limit)
            lines.append(
                style(_C_ACTIVE if idx == base_selected_idx else _C_LABEL, row_plain)
            )
        lines.append("")
        lines.append(
            style(
                _C_DIM,
                truncate_display("↑/↓ select · Enter continue · Esc back", col_limit),
            )
        )
        return lines

    if phase == "other_branch":
        lines.append(style(_C_TITLE, truncate_display("Select base branch", col_limit)))
        if chosen_label:
            lines.append(
                style(_C_MAUVE, truncate_display(f"Target: {chosen_label}", col_limit))
            )
        lines.append("")
        lines.append(
            _render_input_line(
                "Filter",
                other_query,
                other_cursor_pos,
                "type to filter branches",
                ansi=ansi,
                col_limit=col_limit,
            )
        )
        lines.append("")
        if other_branches:
            visible_limit = max(3, max_rows - 8)
            total = len(other_branches)
            sel = max(0, min(total - 1, other_selected_idx))
            half = visible_limit // 2
            start = max(0, min(sel - half, max(0, total - visible_limit)))
            end = min(total, start + visible_limit)
            for idx in range(start, end):
                marker = "▸ " if idx == sel else "  "
                row_plain = truncate_display(
                    f"{marker}{other_branches[idx]}", col_limit
                )
                lines.append(style(_C_ACTIVE if idx == sel else _C_LABEL, row_plain))
        else:
            lines.append(style(_C_DIM, truncate_display("No matching branches", col_limit)))
        lines.append("")
        lines.append(
            style(
                _C_DIM,
                truncate_display(
                    "Type to filter · ↑/↓ select · Enter continue · Esc back", col_limit
                ),
            )
        )
        return lines

    if phase == "input":
        lines.append(style(_C_TITLE, truncate_display("New branch name", col_limit)))
        if chosen_label:
            lines.append(
                style(_C_MAUVE, truncate_display(f"Target: {chosen_label}", col_limit))
            )
        if base_label:
            lines.append(
                style(_C_MAUVE, truncate_display(f"Base: {base_label}", col_limit))
            )
        lines.append("")
        lines.append(
            _render_input_line(
                "Branch",
                branch_text,
                cursor_pos,
                "feature/my-branch",
                ansi=ansi,
                col_limit=col_limit,
            )
        )
        if inline_error:
            lines.append(style(_C_ERROR, truncate_display(inline_error, col_limit)))
        lines.append("")
        lines.append(
            style(
                _C_DIM,
                truncate_display("Enter create · Esc back · Ctrl+C cancel", col_limit),
            )
        )
        return lines

    if phase == "running":
        lines.append(style(_C_TITLE, truncate_display("Preparing worktree...", col_limit)))
        lines.append("")
        lines.append(
            style(
                _C_MAUVE,
                truncate_display(status_text or "Synchronizing main...", col_limit),
            )
        )
        return lines

    color = _C_ERROR if message_kind == "error" else _C_GREEN
    lines.append(style(color, truncate_display(message_text, col_limit)))
    lines.append("")
    hint = "Esc / Enter to close"
    lines.append(style(_C_DIM, truncate_display(hint, col_limit)))
    return lines


def main(args: list[str]) -> dict[str, str] | None:
    from kittens.tui.handler import Handler
    from kittens.tui.loop import Loop
    from kitty.key_encoding import EventType

    cwd = args[1] if len(args) > 1 and args[1] else os.getcwd()
    path_env = args[2] if len(args) > 2 and args[2] else os.environ.get("PATH", "")

    class WorktreeOverlayHandler(Handler):
        overlay_ready_report_needed = True
        use_alternate_screen = True

        def __init__(self) -> None:
            self.phase = "select"
            self.current_path = ""
            self.worktrees: list[Worktree] = []
            self.labels: list[str] = []
            self.selected_idx = 0
            self.current_worktree: Worktree | None = None
            self.base_options: list[BaseOption] = []
            self.base_selected_idx = 0
            self.chosen_base_ref = ""
            self.chosen_base_sync = True
            self.chosen_base_label = ""
            self.input_prev_phase = "base"
            self.all_branches: list[str] = []
            self.filtered_branches: list[str] = []
            self.other_query = ""
            self.other_cursor_pos = 0
            self.other_selected_idx = 0
            self.branch_text = ""
            self.cursor_pos = 0
            self.inline_error = ""
            self.status_text = ""
            self.message_text = ""
            self.message_kind = "info"
            self.result: dict[str, str] | None = None
            self._auto_close_handle: Any = None
            self._closed = False

            try:
                (
                    self.current_path,
                    self.worktrees,
                    occupied_flags,
                    self.labels,
                ) = discover_worktrees(cwd)
                self.selected_idx = default_selection_index(occupied_flags)
                self.current_worktree = next(
                    (
                        wt
                        for wt in self.worktrees
                        if os.path.abspath(wt.path) == os.path.abspath(self.current_path)
                    ),
                    None,
                )
                head_short_sha = ""
                if self.current_worktree is None or self.current_worktree.branch is None:
                    try:
                        head_short_sha = run_git(
                            ["-C", self.current_path, "rev-parse", "--short", "HEAD"]
                        ).strip()
                    except WorktreeError:
                        head_short_sha = ""
                self.base_options = build_base_options(
                    self.current_worktree, head_short_sha
                )
            except WorktreeError as exc:
                self.phase = "message"
                self.message_text = str(exc)
                self.message_kind = "error"

        def initialize(self) -> None:
            self.draw()

        def on_resize(self, screen_size: Any) -> None:
            self.draw()

        def finalize(self) -> None:
            self._closed = True
            if self._auto_close_handle is not None:
                self._auto_close_handle.cancel()
                self._auto_close_handle = None
            self.cmd.set_cursor_visible(True)

        @Handler.atomic_update
        def draw(self) -> None:
            cols = self.screen_size.cols
            rows = self.screen_size.rows
            base_labels = [opt.label for opt in self.base_options]
            panel_kwargs: dict[str, Any] = {
                "phase": self.phase,
                "labels": self.labels,
                "selected_idx": self.selected_idx,
                "base_options": base_labels,
                "base_selected_idx": self.base_selected_idx,
                "base_label": self.chosen_base_label,
                "other_branches": self.filtered_branches,
                "other_selected_idx": self.other_selected_idx,
                "other_query": self.other_query,
                "other_cursor_pos": self.other_cursor_pos,
                "branch_text": self.branch_text,
                "cursor_pos": self.cursor_pos,
                "inline_error": self.inline_error,
                "status_text": self.status_text,
                "message_text": self.message_text,
                "message_kind": self.message_kind,
                "max_cols": max(20, cols - 4),
                "max_rows": rows,
            }
            plain_lines = render_worktree_panel(**panel_kwargs, ansi=False)
            styled_lines = render_worktree_panel(**panel_kwargs, ansi=True)
            block_w = max((visible_len(ln) for ln in plain_lines), default=0)
            start_row = max(0, (rows - len(styled_lines)) // 2)
            start_col = max(0, (cols - block_w) // 2)

            self.cmd.clear_screen()
            self.cmd.set_cursor_visible(False)
            for offset, styled in enumerate(styled_lines):
                self.cmd.set_cursor_position(start_col, start_row + offset)
                self.write(styled)

        def _edit_field(self, field: str, cursor_field: str, new_text: str, new_cursor: int) -> None:
            setattr(self, field, new_text)
            setattr(self, cursor_field, new_cursor)
            if field == "other_query":
                self.filtered_branches = filter_branches(self.all_branches, new_text)
                if self.filtered_branches:
                    self.other_selected_idx = max(
                        0, min(self.other_selected_idx, len(self.filtered_branches) - 1)
                    )
                else:
                    self.other_selected_idx = 0
            else:
                self.inline_error = ""
            self.draw()

        def _insert_text(self, raw_text: str) -> None:
            cleaned = raw_text.replace("\r", "").replace("\n", "")
            if not cleaned:
                return
            field, cursor_field = (
                ("other_query", "other_cursor_pos")
                if self.phase == "other_branch"
                else ("branch_text", "cursor_pos")
            )
            text = getattr(self, field)
            pos = getattr(self, cursor_field)
            self._edit_field(
                field,
                cursor_field,
                text[:pos] + cleaned + text[pos:],
                pos + len(cleaned),
            )

        def _delete_prev_word(self, field: str, cursor_field: str) -> None:
            pos = getattr(self, cursor_field)
            if pos == 0:
                return
            text = getattr(self, field)
            left = text[:pos]
            right = text[pos:]
            trimmed = left.rstrip()
            cut = trimmed.rfind(" ")
            slash_cut = trimmed.rfind("/")
            idx = max(cut, slash_cut)
            new_left = "" if idx < 0 else trimmed[: idx + 1]
            self._edit_field(field, cursor_field, new_left + right, len(new_left))

        def _handle_text_key(
            self, key_event: Any, field: str, cursor_field: str
        ) -> bool:
            text = getattr(self, field)
            pos = getattr(self, cursor_field)
            if key_event.key == "BACKSPACE":
                if pos > 0:
                    self._edit_field(
                        field, cursor_field, text[: pos - 1] + text[pos:], pos - 1
                    )
                return True
            if key_event.key in ("DELETE", "KP_DELETE"):
                if pos < len(text):
                    self._edit_field(
                        field, cursor_field, text[:pos] + text[pos + 1 :], pos
                    )
                return True
            if key_event.key in ("LEFT", "KP_LEFT"):
                if pos > 0:
                    setattr(self, cursor_field, pos - 1)
                    self.draw()
                return True
            if key_event.key in ("RIGHT", "KP_RIGHT"):
                if pos < len(text):
                    setattr(self, cursor_field, pos + 1)
                    self.draw()
                return True
            if key_event.key == "HOME" or key_event.matches("ctrl+a"):
                if pos != 0:
                    setattr(self, cursor_field, 0)
                    self.draw()
                return True
            if key_event.key == "END" or key_event.matches("ctrl+e"):
                if pos != len(text):
                    setattr(self, cursor_field, len(text))
                    self.draw()
                return True
            if key_event.matches("ctrl+u"):
                self._edit_field(field, cursor_field, text[pos:], 0)
                return True
            if key_event.matches("ctrl+w"):
                self._delete_prev_word(field, cursor_field)
                return True
            if (
                key_event.text
                and not (
                    key_event.ctrl
                    or key_event.alt
                    or key_event.super
                    or key_event.hyper
                    or key_event.meta
                )
            ):
                self._insert_text(key_event.text)
                return True
            return False

        def _start_worker(self, target: Worktree, branch_name: str) -> None:
            self.phase = "running"
            self.status_text = "Inspecting target worktree..."
            self.draw()
            loop = self.asyncio_loop

            def post(fn: Callable[[], None]) -> None:
                if self._closed or loop.is_closed():
                    return
                try:
                    loop.call_soon_threadsafe(fn)
                except RuntimeError:
                    pass

            def on_status(msg: str) -> None:
                def _update() -> None:
                    if self.phase == "running":
                        self.status_text = msg
                        self.draw()

                post(_update)

            def finish_ok(res: dict[str, str]) -> None:
                if res.get("action") == "launch":
                    self.result = res
                    self.quit_loop(0)
                    return
                self.phase = "message"
                self.message_kind = "info"
                self.message_text = f"✓ Switched current worktree to {res['branch']}."
                self.result = res
                self.draw()
                if not self._closed and not loop.is_closed():
                    self._auto_close_handle = loop.call_later(1.2, self.quit_loop, 0)

            def finish_err(err_msg: str) -> None:
                self.phase = "message"
                self.message_kind = "error"
                self.message_text = err_msg
                self.result = None
                self.draw()

            def worker() -> None:
                try:
                    res = execute_worktree_switch(
                        self.current_path,
                        self.worktrees,
                        target,
                        branch_name,
                        path_env,
                        base_ref=self.chosen_base_ref,
                        sync_base=self.chosen_base_sync,
                        on_status=on_status,
                    )
                except WorktreeError as exc:
                    post(lambda msg=str(exc): finish_err(msg))
                except Exception as exc:
                    post(lambda msg=str(exc): finish_err(msg or "Unexpected worktree error."))
                else:
                    post(lambda r=res: finish_ok(r))

            threading.Thread(target=worker, daemon=True).start()

        def on_text(self, text: str, in_bracketed_paste: bool = False) -> None:
            if self.phase in ("input", "other_branch"):
                self._insert_text(text)

        def on_key_event(
            self, key_event: Any, in_bracketed_paste: bool = False
        ) -> None:
            if key_event.type is EventType.RELEASE:
                return
            if key_event.type not in (EventType.PRESS, EventType.REPEAT):
                return

            if key_event.matches("ctrl+c"):
                self.result = None
                self.quit_loop(0)
                return

            if self.phase == "select":
                if key_event.key == "ESCAPE" or key_event.text == "q":
                    self.result = None
                    self.quit_loop(0)
                elif (
                    key_event.key in ("UP", "KP_UP")
                    or key_event.matches("shift+tab")
                    or key_event.text == "k"
                ):
                    self.selected_idx = (self.selected_idx - 1) % len(self.labels)
                    self.draw()
                elif (
                    key_event.key in ("DOWN", "KP_DOWN", "TAB")
                    or key_event.text == "j"
                ):
                    self.selected_idx = (self.selected_idx + 1) % len(self.labels)
                    self.draw()
                elif key_event.key in ("ENTER", "KP_ENTER"):
                    self.base_selected_idx = 0
                    self.phase = "base"
                    self.draw()
                return

            if self.phase == "base":
                if key_event.key == "ESCAPE":
                    self.phase = "select"
                    self.draw()
                elif (
                    key_event.key in ("UP", "KP_UP")
                    or key_event.matches("shift+tab")
                    or key_event.text == "k"
                ):
                    self.base_selected_idx = (self.base_selected_idx - 1) % len(
                        self.base_options
                    )
                    self.draw()
                elif (
                    key_event.key in ("DOWN", "KP_DOWN", "TAB")
                    or key_event.text == "j"
                ):
                    self.base_selected_idx = (self.base_selected_idx + 1) % len(
                        self.base_options
                    )
                    self.draw()
                elif key_event.key in ("ENTER", "KP_ENTER"):
                    opt = self.base_options[self.base_selected_idx]
                    if opt.kind == "other":
                        if not self.all_branches:
                            try:
                                self.all_branches = list_available_branches(
                                    self.current_path
                                )
                            except WorktreeError as exc:
                                self.phase = "message"
                                self.message_kind = "error"
                                self.message_text = str(exc)
                                self.draw()
                                return
                        self.other_query = ""
                        self.other_cursor_pos = 0
                        self.other_selected_idx = 0
                        self.filtered_branches = list(self.all_branches)
                        self.phase = "other_branch"
                        self.draw()
                    else:
                        self.chosen_base_ref = opt.ref
                        self.chosen_base_sync = opt.kind == "main"
                        self.chosen_base_label = opt.label
                        self.input_prev_phase = "base"
                        self.inline_error = ""
                        self.phase = "input"
                        self.draw()
                return

            if self.phase == "other_branch":
                if key_event.key == "ESCAPE":
                    self.phase = "base"
                    self.draw()
                    return
                if key_event.key in ("UP", "KP_UP") or key_event.matches("shift+tab"):
                    if self.filtered_branches:
                        self.other_selected_idx = (
                            self.other_selected_idx - 1
                        ) % len(self.filtered_branches)
                        self.draw()
                    return
                if key_event.key in ("DOWN", "KP_DOWN", "TAB"):
                    if self.filtered_branches:
                        self.other_selected_idx = (
                            self.other_selected_idx + 1
                        ) % len(self.filtered_branches)
                        self.draw()
                    return
                if key_event.key in ("ENTER", "KP_ENTER"):
                    if self.filtered_branches:
                        branch = self.filtered_branches[self.other_selected_idx]
                        self.chosen_base_ref = branch
                        self.chosen_base_sync = False
                        self.chosen_base_label = branch
                        self.input_prev_phase = "other_branch"
                        self.inline_error = ""
                        self.phase = "input"
                        self.draw()
                    return
                self._handle_text_key(key_event, "other_query", "other_cursor_pos")
                return

            if self.phase == "input":
                if key_event.key == "ESCAPE":
                    self.inline_error = ""
                    self.phase = self.input_prev_phase
                    self.draw()
                    return
                if key_event.key in ("ENTER", "KP_ENTER"):
                    try:
                        branch_name = validate_branch_name(self.branch_text)
                    except WorktreeError as exc:
                        self.inline_error = str(exc)
                        self.draw()
                        return
                    target = self.worktrees[self.selected_idx]
                    self._start_worker(target, branch_name)
                    return
                self._handle_text_key(key_event, "branch_text", "cursor_pos")
                return

            if self.phase == "running":
                return

            if self.phase == "message":
                if (
                    key_event.key in ("ESCAPE", "ENTER", "KP_ENTER")
                    or key_event.text in ("q", " ")
                ):
                    self.quit_loop(0)

    tui_handler = WorktreeOverlayHandler()
    Loop().loop(tui_handler)
    return tui_handler.result


@result_handler(has_ready_notification=True)
def handle_result(
    args: list[str], answer: Any, target_window_id: int, boss: Any
) -> None:
    pass
