"""Kitty overlay session resume picker for agy with pinned-first sorting."""

from __future__ import annotations

from datetime import datetime, timezone
import importlib.util
import os
from pathlib import Path
import re
from typing import Any, Sequence
import unicodedata

from kittens.tui.handler import result_handler

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_FRAC_SECONDS_RE = re.compile(r"\.(\d{6})\d+")

_C_LABEL = "\033[38;2;200;190;208m"
_C_TITLE = "\033[1;38;2;216;163;188m"
_C_ACTIVE = "\033[1;38;2;216;143;176m"
_C_MAUVE = "\033[38;2;184;160;216m"
_C_DIM = "\033[38;2;125;107;132m"
_C_GREEN = "\033[38;2;165;194;176m"
_C_ERROR = "\033[1;38;2;235;120;145m"
_RESET = "\033[0m"

_SESSION_PINS_MOD: Any | None = None


def _get_session_pins() -> Any:
    """Load agy/session_pins.py lazily without relying on module __file__."""
    global _SESSION_PINS_MOD
    if _SESSION_PINS_MOD is not None:
        return _SESSION_PINS_MOD

    candidates: list[Path] = []
    mod_file = globals().get("__file__")
    if isinstance(mod_file, str) and mod_file:
        candidates.append(Path(mod_file).resolve().parent.parent / "agy" / "session_pins.py")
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


def visible_len(s: str) -> int:
    clean = _ANSI_RE.sub("", s)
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


def format_relative_time(iso_ts: str, now: datetime | None = None) -> str:
    """Format SQLite / RFC3339 timestamps (including nanoseconds) as relative age."""
    raw = (iso_ts or "").strip()
    if not raw:
        return ""
    normalized = raw.replace("Z", "+00:00").replace(" ", "T", 1)
    normalized = _FRAC_SECONDS_RE.sub(r".\1", normalized)
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    ref = now or datetime.now(timezone.utc)
    diff = int((ref - dt).total_seconds())
    if diff < 60:
        return "just now"
    mins = diff // 60
    if mins < 60:
        return f"{mins}m ago"
    hours = mins // 60
    if hours < 24:
        return f"{hours}h ago"
    days = hours // 24
    if days < 14:
        return f"{days}d ago"
    weeks = days // 7
    if weeks < 8:
        return f"{weeks}w ago"
    months = max(1, days // 30)
    return f"{months}mo ago"


def abbrev_workspace(path: str, home: str | None = None, max_len: int = 24) -> str:
    """Shorten a workspace path for right-aligned resume rows."""
    if not path:
        return ""
    home_dir = home if home is not None else str(Path.home())
    if path == home_dir:
        short = "~"
    elif home_dir and path.startswith(home_dir + "/"):
        short = "~" + path[len(home_dir) :]
    else:
        short = path
    if len(short) <= max_len:
        return short
    parts = [p for p in short.split("/") if p]
    if len(parts) <= 1:
        return "…" + short[-(max_len - 1) :]
    prefix = "~/" if short.startswith("~/") else "/"
    if short.startswith("~/"):
        parts = parts[1:]
    if len(parts) >= 2:
        candidate = prefix + "…/" + parts[-1]
        if len(candidate) <= max_len:
            return candidate
    tail = parts[-1]
    if len(tail) >= max_len:
        return "…" + tail[-(max_len - 1) :]
    return "…/" + tail


def filter_conversations(items: Sequence[Any], query: str) -> list[Any]:
    """Filter conversations with case-insensitive multi-token matching."""
    tokens = [tok.lower() for tok in query.split() if tok.strip()]
    if not tokens:
        return list(items)
    matched: list[Any] = []
    for item in items:
        haystack = " ".join(
            [
                str(getattr(item, "title", "") or ""),
                str(getattr(item, "preview", "") or ""),
                str(getattr(item, "id", "") or ""),
                " ".join(getattr(item, "workspace_paths", ()) or ()),
            ]
        ).lower()
        if all(tok in haystack for tok in tokens):
            matched.append(item)
    return matched


def build_display_rows(items: Sequence[Any]) -> list[tuple[str, Any]]:
    """Build display rows with `Pinned` and `Recent` headers when pinned sessions exist."""
    if not items:
        return []
    has_pinned = any(bool(getattr(item, "pinned", False)) for item in items)
    if not has_pinned:
        return [("item", item) for item in items]

    rows: list[tuple[str, Any]] = []
    in_pinned = False
    in_recent = False
    for item in items:
        is_pinned = bool(getattr(item, "pinned", False))
        if is_pinned and not in_pinned:
            rows.append(("header", "Pinned"))
            in_pinned = True
        elif not is_pinned and not in_recent:
            rows.append(("header", "Recent"))
            in_recent = True
        rows.append(("item", item))
    return rows


def render_resume_panel(
    *,
    items: Sequence[Any],
    selected_idx: int,
    query: str,
    all_workspaces: bool,
    current_conv_id: str,
    max_cols: int = 90,
    max_rows: int = 24,
    scroll_offset: int = 0,
    status_msg: str = "",
    ansi: bool = True,
    now: datetime | None = None,
) -> tuple[list[str], int]:
    """Render the Dark-Sakura Resume Session overlay and return `(lines, scroll_offset)`."""
    col_limit = max(32, max_cols)
    row_limit = max(8, max_rows)

    def style(prefix: str, text: str) -> str:
        return f"{prefix}{text}{_RESET}" if ansi else text

    scope_label = "[All workspaces]" if all_workspaces else "[Current folder]"
    header_plain = f"✦ Resume Session  {scope_label}  ({len(items)})"
    header_plain_trunc = truncate_display(header_plain, col_limit)
    if ansi:
        header_line = (
            f"{_C_TITLE}✦ Resume Session{_RESET}  "
            f"{_C_MAUVE}{scope_label}{_RESET}  "
            f"{_C_DIM}({len(items)}){_RESET}"
        )
        if visible_len(header_line) > col_limit:
            header_line = style(_C_TITLE, header_plain_trunc)
    else:
        header_line = header_plain_trunc

    if query:
        search_plain = truncate_display(f"Search: {query}▏", col_limit)
        if ansi:
            q_trunc = truncate_display(query, max(4, col_limit - 9))
            search_line = f"{_C_ACTIVE}Search:{_RESET} {_C_LABEL}{q_trunc}{_C_ACTIVE}▏{_RESET}"
        else:
            search_line = search_plain
    else:
        search_plain = truncate_display("Search: type to filter...", col_limit)
        if ansi:
            search_line = f"{_C_ACTIVE}Search:{_RESET} {_C_DIM}type to filter...{_RESET}"
        else:
            search_line = search_plain

    footer_text = "↑/↓ navigate  Enter resume  Alt+Enter new tab  Alt+K pin/unpin  Tab folder/all  Esc cancel"
    footer_line = style(_C_DIM, truncate_display(footer_text, col_limit))

    # Reserve: header, search, blank, [optional status + blank], blank, footer
    chrome_rows = 5 + (1 if status_msg else 0)
    list_budget = max(1, row_limit - chrome_rows)

    display_rows = build_display_rows(items)
    new_scroll = max(0, scroll_offset)

    if not display_rows:
        body_lines = [style(_C_DIM, truncate_display("No matching conversations.", col_limit))]
        new_scroll = 0
    else:
        item_positions = [idx for idx, (kind, _) in enumerate(display_rows) if kind == "item"]
        clamped_sel = max(0, min(len(item_positions) - 1, selected_idx))
        selected_row = item_positions[clamped_sel]

        if new_scroll > selected_row:
            new_scroll = selected_row
            if selected_row > 0 and display_rows[selected_row - 1][0] == "header":
                new_scroll = selected_row - 1
        elif selected_row >= new_scroll + list_budget:
            new_scroll = selected_row - list_budget + 1

        max_scroll = max(0, len(display_rows) - list_budget)
        new_scroll = max(0, min(max_scroll, new_scroll))

        visible_slice = display_rows[new_scroll : new_scroll + list_budget]
        body_lines = []
        home = str(Path.home())
        for row_idx, (kind, payload) in enumerate(visible_slice, start=new_scroll):
            if kind == "header":
                body_lines.append(style(_C_MAUVE, truncate_display(f"── {payload} ──", col_limit)))
                continue

            item_idx = item_positions.index(row_idx)
            is_selected = item_idx == clamped_sel
            is_current = bool(current_conv_id and payload.id == current_conv_id)
            is_pinned = bool(getattr(payload, "pinned", False))

            age = format_relative_time(getattr(payload, "last_modified", ""), now=now)
            ws_str = ""
            if all_workspaces:
                ws_paths = getattr(payload, "workspace_paths", ()) or ()
                if ws_paths:
                    ws_str = abbrev_workspace(ws_paths[0], home=home, max_len=20)
            meta_parts = [p for p in (ws_str, age) if p]
            meta_plain = " · ".join(meta_parts)

            pointer = "▸ " if is_selected else "  "
            pin_plain = "📌 " if is_pinned else ""
            curr_plain = " current" if is_current else ""

            meta_width = visible_len(meta_plain) + 2 if meta_plain else 0
            title_budget = max(
                10,
                col_limit - visible_len(pointer) - visible_len(pin_plain) - visible_len(curr_plain) - meta_width,
            )
            title_plain = truncate_display(
                str(getattr(payload, "title", "") or payload.id[:8]), title_budget
            )

            left_plain = f"{pointer}{pin_plain}{title_plain}{curr_plain}"
            if meta_plain:
                gap = max(2, col_limit - visible_len(left_plain) - visible_len(meta_plain))
                row_plain = truncate_display(f"{left_plain}{' ' * gap}{meta_plain}", col_limit)
            else:
                row_plain = truncate_display(left_plain, col_limit)

            if not ansi:
                body_lines.append(row_plain)
                continue

            title_color = _C_ACTIVE if is_selected else _C_LABEL
            ptr_color = _C_ACTIVE if is_selected else _C_DIM
            pin_styled = f"{_C_ACTIVE}📌 {_RESET}" if is_pinned else ""
            curr_styled = f" {_C_ACTIVE}current{_RESET}" if is_current else ""
            left_styled = f"{ptr_color}{pointer}{_RESET}{pin_styled}{title_color}{title_plain}{_RESET}{curr_styled}"
            if meta_plain:
                gap = max(2, col_limit - visible_len(left_plain) - visible_len(meta_plain))
                body_lines.append(f"{left_styled}{' ' * gap}{_C_DIM}{meta_plain}{_RESET}")
            else:
                body_lines.append(left_styled)

    lines: list[str] = [header_line, search_line, "", *body_lines, ""]
    if status_msg:
        lines.append(style(_C_GREEN, truncate_display(status_msg, col_limit)))
    lines.append(footer_line)
    return lines, new_scroll


def main(args: list[str]) -> dict[str, str] | None:
    from kittens.tui.handler import Handler
    from kittens.tui.loop import Loop
    from kitty.key_encoding import EventType

    pins = _get_session_pins()
    cwd = args[1] if len(args) > 1 and args[1] else os.getcwd()
    current_conv_id = args[2].strip() if len(args) > 2 else ""
    agy_pid: int | None = None
    if len(args) > 3 and args[3].strip():
        try:
            agy_pid = int(args[3].strip())
        except ValueError:
            agy_pid = None

    class ResumeOverlayHandler(Handler):
        overlay_ready_report_needed = True
        use_alternate_screen = True

        def __init__(self) -> None:
            self.all_workspaces = False
            self.all_items = pins.list_conversations(cwd=cwd, all_workspaces=False)
            if not self.all_items and cwd:
                self.all_workspaces = True
                self.all_items = pins.list_conversations(cwd=cwd, all_workspaces=True)
            self.query = ""
            self.filtered = list(self.all_items)
            self.selected_idx = 0
            self.scroll_offset = 0
            self.status_msg = ""
            self.result: dict[str, str] | None = None

        def _reload(self, keep_id: str | None = None) -> None:
            self.all_items = pins.list_conversations(
                cwd=cwd, all_workspaces=self.all_workspaces
            )
            self.filtered = filter_conversations(self.all_items, self.query)
            if keep_id:
                for idx, item in enumerate(self.filtered):
                    if item.id == keep_id:
                        self.selected_idx = idx
                        return
            self.selected_idx = max(0, min(len(self.filtered) - 1, self.selected_idx))

        def _apply_filter(self) -> None:
            prev_id = (
                self.filtered[self.selected_idx].id
                if 0 <= self.selected_idx < len(self.filtered)
                else None
            )
            self.filtered = filter_conversations(self.all_items, self.query)
            self.scroll_offset = 0
            if prev_id:
                for idx, item in enumerate(self.filtered):
                    if item.id == prev_id:
                        self.selected_idx = idx
                        return
            self.selected_idx = 0

        def initialize(self) -> None:
            self.draw()

        def on_resize(self, screen_size: Any) -> None:
            self.draw()

        def finalize(self) -> None:
            self.cmd.set_cursor_visible(True)

        @Handler.atomic_update
        def draw(self) -> None:
            cols = self.screen_size.cols
            rows = self.screen_size.rows
            max_cols = max(32, min(104, cols - 4))
            max_rows = max(8, rows - 2)
            plain_lines, _ = render_resume_panel(
                items=self.filtered,
                selected_idx=self.selected_idx,
                query=self.query,
                all_workspaces=self.all_workspaces,
                current_conv_id=current_conv_id,
                max_cols=max_cols,
                max_rows=max_rows,
                scroll_offset=self.scroll_offset,
                status_msg=self.status_msg,
                ansi=False,
            )
            styled_lines, self.scroll_offset = render_resume_panel(
                items=self.filtered,
                selected_idx=self.selected_idx,
                query=self.query,
                all_workspaces=self.all_workspaces,
                current_conv_id=current_conv_id,
                max_cols=max_cols,
                max_rows=max_rows,
                scroll_offset=self.scroll_offset,
                status_msg=self.status_msg,
                ansi=True,
            )
            block_w = max((visible_len(ln) for ln in plain_lines), default=0)
            start_row = max(0, (rows - len(styled_lines)) // 2)
            start_col = max(0, (cols - block_w) // 2)

            self.cmd.clear_screen()
            self.cmd.set_cursor_visible(False)
            for offset, styled in enumerate(styled_lines):
                self.cmd.set_cursor_position(start_col, start_row + offset)
                self.write(styled)

        def _insert_text(self, raw_text: str) -> None:
            cleaned = raw_text.replace("\r", "").replace("\n", "")
            if not cleaned:
                return
            self.query += cleaned
            self.status_msg = ""
            self._apply_filter()
            self.draw()

        def _delete_prev_word(self) -> None:
            if not self.query:
                return
            trimmed = self.query.rstrip()
            cut = trimmed.rfind(" ")
            self.query = "" if cut < 0 else trimmed[: cut + 1]
            self.status_msg = ""
            self._apply_filter()
            self.draw()

        def _selected_item(self) -> Any | None:
            if 0 <= self.selected_idx < len(self.filtered):
                return self.filtered[self.selected_idx]
            return None

        def on_text(self, text: str, in_bracketed_paste: bool = False) -> None:
            self._insert_text(text)

        def on_key_event(
            self, key_event: Any, in_bracketed_paste: bool = False
        ) -> None:
            if key_event.type not in (EventType.PRESS, EventType.REPEAT):
                return

            if key_event.matches("ctrl+c") or key_event.key == "ESCAPE":
                self.result = None
                self.quit_loop(0)
                return

            if key_event.key in ("UP", "KP_UP") or key_event.matches("ctrl+p"):
                if self.filtered:
                    self.selected_idx = (self.selected_idx - 1) % len(self.filtered)
                    self.status_msg = ""
                    self.draw()
                return

            if key_event.key in ("DOWN", "KP_DOWN") or key_event.matches("ctrl+n"):
                if self.filtered:
                    self.selected_idx = (self.selected_idx + 1) % len(self.filtered)
                    self.status_msg = ""
                    self.draw()
                return

            if key_event.key == "PAGE_UP":
                if self.filtered:
                    step = max(1, (self.screen_size.rows - 8) // 2)
                    self.selected_idx = max(0, self.selected_idx - step)
                    self.draw()
                return

            if key_event.key == "PAGE_DOWN":
                if self.filtered:
                    step = max(1, (self.screen_size.rows - 8) // 2)
                    self.selected_idx = min(len(self.filtered) - 1, self.selected_idx + step)
                    self.draw()
                return

            if key_event.key == "TAB" or key_event.matches("shift+tab"):
                self.all_workspaces = not self.all_workspaces
                self.scroll_offset = 0
                self.status_msg = ""
                self._reload()
                self.draw()
                return

            if key_event.matches("alt+shift+k"):
                item = self._selected_item()
                if item is not None:
                    was_pinned = pins.unpin(item.id)
                    if was_pinned:
                        pins.sync_agy_annotation_pin(item.id, False)
                    if agy_pid is not None and item.id == current_conv_id:
                        pins.nudge_agy_statusline(agy_pid)
                    self.status_msg = "Unpinned." if was_pinned else "Not pinned."
                    self._reload(keep_id=item.id)
                    self.draw()
                return

            if key_event.matches("alt+k"):
                item = self._selected_item()
                if item is not None:
                    now_pinned = pins.toggle_pin(item.id)
                    pins.sync_agy_annotation_pin(item.id, now_pinned)
                    if agy_pid is not None and item.id == current_conv_id:
                        pins.nudge_agy_statusline(agy_pid)
                    self.status_msg = "📌 Pinned" if now_pinned else "Unpinned"
                    self._reload(keep_id=item.id)
                    self.draw()
                return

            if key_event.key in ("ENTER", "KP_ENTER"):
                item = self._selected_item()
                if item is None:
                    return
                if key_event.alt:
                    target_cwd = (
                        item.workspace_paths[0]
                        if getattr(item, "workspace_paths", ())
                        else cwd
                    )
                    self.result = {
                        "action": "resume_tab",
                        "conversation_id": item.id,
                        "cwd": target_cwd,
                    }
                else:
                    self.result = {
                        "action": "resume",
                        "conversation_id": item.id,
                    }
                self.quit_loop(0)
                return

            if key_event.key == "BACKSPACE":
                if self.query:
                    self.query = self.query[:-1]
                    self.status_msg = ""
                    self._apply_filter()
                    self.draw()
                return

            if key_event.matches("ctrl+u"):
                if self.query:
                    self.query = ""
                    self.status_msg = ""
                    self._apply_filter()
                    self.draw()
                return

            if key_event.matches("ctrl+w"):
                self._delete_prev_word()
                return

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

    tui_handler = ResumeOverlayHandler()
    Loop().loop(tui_handler)
    return tui_handler.result


@result_handler(has_ready_notification=True)
def handle_result(
    args: list[str], answer: Any, target_window_id: int, boss: Any
) -> None:
    pass
