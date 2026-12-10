"""Single-line Kitty overlay effort picker for Orchestrator."""

from __future__ import annotations

from typing import Any

from kittens.tui.handler import result_handler

_C_LABEL = "\033[38;2;200;190;208m"
_C_FILLED = "\033[38;2;184;160;216m"
_C_ACTIVE = "\033[1;38;2;216;143;176m"
_C_EMPTY = "\033[38;2;125;107;132m"
_RESET = "\033[0m"


def render_effort_line(levels: list[str], idx: int, *, ansi: bool = True) -> str:
    """Render a single-line effort slider matching agy's /model Effort bar."""
    if not levels:
        levels = ["low", "medium", "high"]
    idx = max(0, min(len(levels) - 1, idx))

    filled = "●━━━━━━━" * idx
    active = "◉"
    empty = "───────○" * (len(levels) - 1 - idx)
    max_label_w = max(len(x) for x in levels)
    label = f"{levels[idx]:<{max_label_w}}"

    if not ansi:
        return f"Effort    {filled}{active}{empty}    {label}"

    return (
        f"{_C_LABEL}Effort{_RESET}    "
        f"{_C_FILLED}{filled}{_RESET}"
        f"{_C_ACTIVE}{active}{_RESET}"
        f"{_C_EMPTY}{empty}{_RESET}    "
        f"{_C_ACTIVE}{label}{_RESET}"
    )


def main(args: list[str]) -> dict[str, str] | None:
    from kittens.tui.handler import Handler
    from kittens.tui.loop import Loop
    from kitty.key_encoding import EventType

    class EffortOverlayHandler(Handler):
        overlay_ready_report_needed = True
        use_alternate_screen = True

        def __init__(self, levels: list[str], initial_idx: int) -> None:
            self.levels = levels or ["low", "medium", "high"]
            self.idx = max(0, min(len(self.levels) - 1, initial_idx))
            self.chosen: str | None = None

        def initialize(self) -> None:
            self.draw()

        def on_resize(self, screen_size: Any) -> None:
            self.draw()

        @Handler.atomic_update
        def draw(self) -> None:
            plain = render_effort_line(self.levels, self.idx, ansi=False)
            styled = render_effort_line(self.levels, self.idx, ansi=True)
            row = max(0, (self.screen_size.rows - 1) // 2)
            col = max(0, (self.screen_size.cols - len(plain)) // 2)
            self.cmd.clear_screen()
            self.cmd.set_cursor_visible(False)
            self.cmd.set_cursor_position(col, row)
            self.write(styled)

        def on_key_event(
            self, key_event: Any, in_bracketed_paste: bool = False
        ) -> None:
            if key_event.type is EventType.RELEASE:
                if key_event.key in ("LEFT_SHIFT", "RIGHT_SHIFT"):
                    self.chosen = self.levels[self.idx]
                    self.quit_loop(0)
                return

            if key_event.type not in (EventType.PRESS, EventType.REPEAT):
                return

            if key_event.key in ("TAB", "RIGHT", "KP_RIGHT") or key_event.text == "l":
                self.idx = (self.idx + 1) % len(self.levels)
                self.draw()
            elif key_event.key in ("LEFT", "KP_LEFT") or key_event.text == "h":
                self.idx = (self.idx - 1) % len(self.levels)
                self.draw()
            elif key_event.key in ("ENTER", "KP_ENTER") or key_event.text == " ":
                self.chosen = self.levels[self.idx]
                self.quit_loop(0)
            elif (
                key_event.key == "ESCAPE"
                or key_event.matches("ctrl+c")
                or key_event.text == "q"
            ):
                self.chosen = None
                self.quit_loop(0)

        def finalize(self) -> None:
            self.cmd.set_cursor_visible(True)

    levels = (
        [x.strip().lower() for x in args[1].split(",") if x.strip()]
        if len(args) > 1
        else ["low", "medium", "high", "xhigh"]
    )
    try:
        initial_idx = int(args[2]) if len(args) > 2 else 0
    except ValueError:
        initial_idx = 0

    tui_handler = EffortOverlayHandler(levels, initial_idx)
    Loop().loop(tui_handler)
    return {"effort": tui_handler.chosen} if tui_handler.chosen is not None else None


@result_handler(has_ready_notification=True)
def handle_result(
    args: list[str], answer: Any, target_window_id: int, boss: Any
) -> None:
    pass
