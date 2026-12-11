"""Single-line Kitty overlay model picker for agy."""

from __future__ import annotations

from typing import Any

from kittens.tui.handler import result_handler

_C_LABEL = "\033[38;2;200;190;208m"
_C_ACTIVE = "\033[1;38;2;216;143;176m"
_C_EMPTY = "\033[38;2;125;107;132m"
_RESET = "\033[0m"

_DEFAULT_MODELS = [
    "Gemini 4 Neon",
    "Gemini 4 Carbon",
    "Gemini 4 Hydrogen",
    "Orchestrator",
]


def render_model_line(
    models: list[str],
    idx: int,
    *,
    ansi: bool = True,
    max_cols: int | None = None,
) -> str:
    """Render a single-line model picker bar matching hyperagy's dark-sakura palette."""
    if not models:
        models = list(_DEFAULT_MODELS)
    idx = max(0, min(len(models) - 1, idx))

    plain_parts = [
        f"{'◉' if i == idx else '○'} {m}" for i, m in enumerate(models)
    ]
    plain_full = "Model    " + "   ".join(plain_parts)
    compact = max_cols is not None and len(plain_full) > max_cols

    if compact:
        if not ansi:
            return f"Model    ◂  ◉ {models[idx]}  ▸  ({idx + 1}/{len(models)})"
        return (
            f"{_C_LABEL}Model{_RESET}    "
            f"{_C_EMPTY}◂{_RESET}  {_C_ACTIVE}◉ {models[idx]}{_RESET}  "
            f"{_C_EMPTY}▸  ({idx + 1}/{len(models)}){_RESET}"
        )

    if not ansi:
        return plain_full

    styled_parts = [
        f"{_C_ACTIVE}◉ {m}{_RESET}" if i == idx else f"{_C_EMPTY}○ {m}{_RESET}"
        for i, m in enumerate(models)
    ]
    return f"{_C_LABEL}Model{_RESET}    " + "   ".join(styled_parts)


def main(args: list[str]) -> dict[str, str] | None:
    from kittens.tui.handler import Handler
    from kittens.tui.loop import Loop
    from kitty.key_encoding import EventType

    class ModelOverlayHandler(Handler):
        overlay_ready_report_needed = True
        use_alternate_screen = True

        def __init__(self, models: list[str], initial_idx: int) -> None:
            self.models = models or list(_DEFAULT_MODELS)
            self.idx = max(0, min(len(self.models) - 1, initial_idx))
            self.chosen: str | None = None

        def initialize(self) -> None:
            self.draw()

        def on_resize(self, screen_size: Any) -> None:
            self.draw()

        @Handler.atomic_update
        def draw(self) -> None:
            cols = self.screen_size.cols
            plain = render_model_line(
                self.models, self.idx, ansi=False, max_cols=cols
            )
            styled = render_model_line(
                self.models, self.idx, ansi=True, max_cols=cols
            )
            row = max(0, (self.screen_size.rows - 1) // 2)
            col = max(0, (cols - len(plain)) // 2)
            self.cmd.clear_screen()
            self.cmd.set_cursor_visible(False)
            self.cmd.set_cursor_position(col, row)
            self.write(styled)

        def on_key_event(
            self, key_event: Any, in_bracketed_paste: bool = False
        ) -> None:
            if key_event.type is EventType.RELEASE:
                if key_event.key in ("LEFT_CONTROL", "RIGHT_CONTROL"):
                    self.chosen = self.models[self.idx]
                    self.quit_loop(0)
                return

            if key_event.type not in (EventType.PRESS, EventType.REPEAT):
                return

            if (
                key_event.key == "ESCAPE"
                or key_event.matches("ctrl+c")
                or key_event.text == "q"
            ):
                self.chosen = None
                self.quit_loop(0)
            elif (
                key_event.matches("shift+tab")
                or key_event.matches("ctrl+shift+p")
                or key_event.key in ("LEFT", "KP_LEFT", "UP", "KP_UP")
                or key_event.text in ("h", "k")
            ):
                self.idx = (self.idx - 1) % len(self.models)
                self.draw()
            elif (
                key_event.matches("ctrl+p")
                or key_event.key in ("TAB", "RIGHT", "KP_RIGHT", "DOWN", "KP_DOWN")
                or key_event.text in ("p", "l", "j")
            ):
                self.idx = (self.idx + 1) % len(self.models)
                self.draw()
            elif key_event.key in ("ENTER", "KP_ENTER") or key_event.text == " ":
                self.chosen = self.models[self.idx]
                self.quit_loop(0)

        def finalize(self) -> None:
            self.cmd.set_cursor_visible(True)

    models = (
        [x.strip() for x in args[1].split("|") if x.strip()]
        if len(args) > 1
        else list(_DEFAULT_MODELS)
    )
    try:
        initial_idx = int(args[2]) if len(args) > 2 else 0
    except ValueError:
        initial_idx = 0

    tui_handler = ModelOverlayHandler(models, initial_idx)
    Loop().loop(tui_handler)
    return {"model": tui_handler.chosen} if tui_handler.chosen is not None else None


@result_handler(has_ready_notification=True)
def handle_result(
    args: list[str], answer: Any, target_window_id: int, boss: Any
) -> None:
    pass
