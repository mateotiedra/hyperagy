from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import types
import unittest
from unittest.mock import patch


def _load_module(name: str, rel_path: str):
    # Stub kittens.tui.handler when running under plain python3 (outside kitty +runpy).
    if "kittens.tui.handler" not in sys.modules:
        kittens_pkg = sys.modules.setdefault("kittens", types.ModuleType("kittens"))
        tui_pkg = sys.modules.setdefault("kittens.tui", types.ModuleType("kittens.tui"))
        handler_mod = types.ModuleType("kittens.tui.handler")

        def result_handler(**_kwargs):
            def decorator(fn):
                return fn

            return decorator

        handler_mod.result_handler = result_handler
        kittens_pkg.tui = tui_pkg
        tui_pkg.handler = handler_mod
        sys.modules["kittens.tui.handler"] = handler_mod

    mod_path = Path(__file__).resolve().parent.parent / rel_path
    spec = importlib.util.spec_from_file_location(name, mod_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


app_shortcut = _load_module("app_shortcut", "kitty/app_shortcut.py")
effort_overlay = _load_module("effort_overlay", "kitty/effort_overlay.py")
model_overlay = _load_module("model_overlay", "kitty/model_overlay.py")
statusline = _load_module("statusline", "agy/statusline.py")

_MODULE_TMPDIR: tempfile.TemporaryDirectory[str] | None = None
_MODULE_ENV_PATCHER: Any | None = None


def setUpModule() -> None:
    global _MODULE_TMPDIR, _MODULE_ENV_PATCHER
    _MODULE_TMPDIR = tempfile.TemporaryDirectory()
    tmp = Path(_MODULE_TMPDIR.name)
    _MODULE_ENV_PATCHER = patch.dict(
        os.environ,
        {
            "HYPERAGY_SETTINGS_PATH": str(tmp / "settings.json"),
            "HYPERAGY_EFFORT_DIR": str(tmp / "effort"),
        },
    )
    _MODULE_ENV_PATCHER.start()


def tearDownModule() -> None:
    global _MODULE_TMPDIR, _MODULE_ENV_PATCHER
    if _MODULE_ENV_PATCHER is not None:
        _MODULE_ENV_PATCHER.stop()
        _MODULE_ENV_PATCHER = None
    if _MODULE_TMPDIR is not None:
        _MODULE_TMPDIR.cleanup()
        _MODULE_TMPDIR = None


class TestAgyPromptParsing(unittest.TestCase):
    def test_empty_prompt(self) -> None:
        screen = (
            "Some chat output\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            ">\n"
            "────────────────────────────────────────────────────────────────────── ctx 40.6k/1M ──\n"
            "esc to cancel                                            plan · Gemini 4 Neon · medium\n"
        )
        self.assertEqual(app_shortcut._parse_agy_prompt(screen), (True, "", 1))

    def test_single_line_draft(self) -> None:
        screen = (
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "> refactor auth middleware\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "[accept-edits]  ─12%────────────────|────────────────200k─  Claude Opus 5.5 (medium)\n"
        )
        self.assertEqual(
            app_shortcut._parse_agy_prompt(screen),
            (True, "refactor auth middleware", 1),
        )

    def test_multiline_draft(self) -> None:
        screen = (
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "> 1. unify dark-sakura colors\n"
            "  (matching omp palette)\n"
            "  2. add shortcut tests\n"
            "───────────────────────────────────────────────────────────────────── ctx 122.7k/1M ──\n"
        )
        self.assertEqual(
            app_shortcut._parse_agy_prompt(screen),
            (True, "1. unify dark-sakura colors\n(matching omp palette)\n2. add shortcut tests", 3),
        )

    def test_fresh_50_row_session_with_trailing_blanks(self) -> None:
        screen = (
            "\n" * 6
            + "  Welcome to Antigravity CLI\n"
            + "──────────────────────────────────────────────────────────────────────────────────────\n"
            + ">\n"
            + "──────────────────────────────────────────────────────────────────────────────────────\n"
            + "[accept-edits]  ─0%──────────────────|──────────────────1M─   Gemini 4 Neon (medium)\n"
            + "✦ hyperagy > 📁 …/hyperagy-main ⎇ main                                           1/4\n"
            + "\n" * 38
        )
        self.assertEqual(app_shortcut._parse_agy_prompt(screen), (True, "", 1))
        self.assertEqual(
            app_shortcut._parse_agy_status(screen),
            {"mode": "accept-edits", "model": "Gemini 4 Neon", "effort": "medium"},
        )

    def test_compound_sgr_dim_placeholder_treated_as_empty(self) -> None:
        plain = (
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "> Ask anything...\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            + "\n" * 40
        )
        ansi = (
            "\x1b[m\x1b[90m──────────────────────────────────────────────────────────────────────────────────────\n"
            "\x1b[m\x1b[94m>\x1b[39m \x1b[22;2;39mAsk anything...\x1b[m\n"
            "\x1b[m\x1b[90m──────────────────────────────────────────────────────────────────────────────────────\n"
            + "\n" * 40
        )
        self.assertEqual(app_shortcut._parse_agy_prompt(plain, ansi), (True, "", 1))

    def test_open_overlay_returns_not_visible(self) -> None:
        screen = (
            "Select a model:\n"
            "  > Gemini 4 Neon (Medium)\n"
            "Press Enter to select, Esc to cancel\n"
            + "\n" * 45
        )
        self.assertEqual(app_shortcut._parse_agy_prompt(screen), (False, "", 0))

    def test_prompt_with_background_task_banner_below(self) -> None:
        screen = (
            "     ● Verify typecheck and live screenshots\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            ">\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "  ● [11:35:05] pnpm dev --port 3000 running\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "[accept-edits]  ─51%───────────────────|───────────────────1M─  Gemini 4 Neon (high)\n"
            "✦ Effet De Scroll Et Design > 📁 …/website-1 ⎇ website-fresh ?3                  2/3\n"
        )
        self.assertEqual(app_shortcut._parse_agy_prompt(screen), (True, "", 1))
        self.assertEqual(
            app_shortcut._parse_agy_status(screen),
            {"mode": "accept-edits", "model": "Gemini 4 Neon", "effort": "high"},
        )

    def test_multiline_draft_with_multiple_background_tasks_below(self) -> None:
        screen = (
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "> first line of draft\n"
            "  second line of draft\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "  ● [11:35:05] pnpm dev --port 3000 running\n"
            "  ● [11:36:10] vitest watch running\n"
            "  ● [11:37:00] tsc --watch running\n"
            "  ● [11:38:15] docker compose logs -f\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "[accept-edits]  ─51%───────────────────|───────────────────1M─  Gemini 4 Neon (high)\n"
            "✦ Effet De Scroll Et Design > 📁 …/website-1 ⎇ website-fresh ?3                  2/3\n"
        )
        self.assertEqual(
            app_shortcut._parse_agy_prompt(screen),
            (True, "first line of draft\nsecond line of draft", 2),
        )

    def test_boxed_overlay_below_prompt_returns_not_visible(self) -> None:
        overlay_with_markers = (
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            ">\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "Switch Model\n"
            "  Gemini 4 Neon\n"
            "  esc Go Back\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "[accept-edits]  ─20%────────────────|────────────────1M─  Gemini 4 Neon (high)\n"
        )
        self.assertEqual(app_shortcut._parse_agy_prompt(overlay_with_markers), (False, "", 0))

        oversized_boxed_block = (
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            ">\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "  line 1\n"
            "  line 2\n"
            "  line 3\n"
            "  line 4\n"
            "  line 5\n"
            "  line 6\n"
            "  line 7\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "[accept-edits]  ─20%────────────────|────────────────1M─  Gemini 4 Neon (high)\n"
        )
        self.assertEqual(app_shortcut._parse_agy_prompt(oversized_boxed_block), (False, "", 0))

    def test_bottom_docked_model_picker_returns_not_visible(self) -> None:
        screen = (
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            ">\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "Switch Model\n"
            "  Search:\n"
            "  Gemini 4 Neon\n"
            "  Gemini 4 Carbon\n"
            "  Gemini 4 Hydrogen\n"
            "> Orchestrator      (current)\n"
            "▸ Planner   ◂ [Gemini 4 Neon] ▸      1 of 3    Effort    ●━━━━━━━●━━━━━━━◉───────○    high\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3    Effort    ●━━━━━━━◉───────○───────○    medium\n"
            "Keyboard: ↑/↓ Navigate  ←/→ Planner  tab Next Field  enter Select  esc Go Back\n"
            "[accept-edits]  ─20%────────────────|────────────────1M─  Orchestrator (Neon) (high)\n"
        )
        self.assertEqual(app_shortcut._parse_agy_prompt(screen), (False, "", 0))

    def test_prompt_with_background_task_banner_below(self) -> None:
        screen = (
            "     ● Verify typecheck and live screenshots\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            ">\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "  ● [11:35:05] pnpm dev --port 3000 running\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "[accept-edits]  ─51%───────────────────|───────────────────1M─  Gemini 4 Neon (high)\n"
            "✦ Effet De Scroll Et Design > 📁 …/website-1 ⎇ website-fresh ?3                  2/3\n"
        )
        self.assertEqual(app_shortcut._parse_agy_prompt(screen), (True, "", 1))
        self.assertEqual(
            app_shortcut._parse_agy_status(screen),
            {"mode": "accept-edits", "model": "Gemini 4 Neon", "effort": "high"},
        )

    def test_multiline_draft_with_multiple_background_tasks_below(self) -> None:
        screen = (
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "> first line of draft\n"
            "  second line of draft\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "  ● [11:35:05] pnpm dev --port 3000 running\n"
            "  ● [11:36:10] vitest watch running\n"
            "  ● [11:37:00] tsc --watch running\n"
            "  ● [11:38:15] docker compose logs -f\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "[accept-edits]  ─51%───────────────────|───────────────────1M─  Gemini 4 Neon (high)\n"
            "✦ Effet De Scroll Et Design > 📁 …/website-1 ⎇ website-fresh ?3                  2/3\n"
        )
        self.assertEqual(
            app_shortcut._parse_agy_prompt(screen),
            (True, "first line of draft\nsecond line of draft", 2),
        )

    def test_boxed_overlay_below_prompt_returns_not_visible(self) -> None:
        overlay_with_markers = (
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            ">\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "Switch Model\n"
            "  Gemini 4 Neon\n"
            "  esc Go Back\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "[accept-edits]  ─20%────────────────|────────────────1M─  Gemini 4 Neon (high)\n"
        )
        self.assertEqual(app_shortcut._parse_agy_prompt(overlay_with_markers), (False, "", 0))

        oversized_boxed_block = (
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            ">\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "  line 1\n"
            "  line 2\n"
            "  line 3\n"
            "  line 4\n"
            "  line 5\n"
            "  line 6\n"
            "  line 7\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "[accept-edits]  ─20%────────────────|────────────────1M─  Gemini 4 Neon (high)\n"
        )
        self.assertEqual(app_shortcut._parse_agy_prompt(oversized_boxed_block), (False, "", 0))


class TestAgyStatusAndEffort(unittest.TestCase):
    def test_custom_statusline_parsing(self) -> None:
        screen = (
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            ">\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "[default]  ─7%──────────────────────|──────────────────────1M─  Gemini 4 Neon (high)\n"
            "✦ Session Title > 📁 ~/.gemini                                                   1/6\n"
        )
        self.assertEqual(
            app_shortcut._parse_agy_status(screen),
            {"mode": "default", "model": "Gemini 4 Neon", "effort": "high"},
        )

    def test_builtin_statusline_parsing(self) -> None:
        screen = (
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            ">\n"
            "────────────────────────────────────────────────────────────────────── ctx 40.6k/1M ──\n"
            "esc to cancel                                            plan · Gemini 4 Neon · medium\n"
        )
        self.assertEqual(
            app_shortcut._parse_agy_status(screen),
            {"mode": "plan", "model": "Gemini 4 Neon", "effort": "medium"},
        )

    def test_status_parsing_ignores_background_task_banner_text(self) -> None:
        screen = (
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            ">\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "  ● [11:35:05] [plan] fake-model (low) running\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "[accept-edits]  ─51%───────────────────|───────────────────1M─  Gemini 4 Neon (high)\n"
            "✦ Effet De Scroll Et Design > 📁 …/website-1 ⎇ website-fresh ?3                  2/3\n"
        )
        self.assertEqual(
            app_shortcut._parse_agy_status(screen),
            {"mode": "accept-edits", "model": "Gemini 4 Neon", "effort": "high"},
        )

    def test_effort_cycling_4_tiers(self) -> None:
        self.assertEqual(app_shortcut._next_effort("Gemini 4 Neon", "low"), "medium")
        self.assertEqual(app_shortcut._next_effort("Gemini 4 Neon", "medium"), "high")
        self.assertEqual(app_shortcut._next_effort("Gemini 4 Neon", "high"), "medium")
        self.assertEqual(app_shortcut._next_effort("Gemini 4 Neon", "xhigh"), "medium")
        self.assertEqual(
            app_shortcut._effort_levels_for_model("Gemini Helium", "medium"),
            ["medium", "high"],
        )
        self.assertEqual(
            app_shortcut._effort_levels_for_model("Gemini 4 Neon", "low"),
            ["medium", "high"],
        )
        self.assertEqual(
            app_shortcut._effort_levels_for_model("Gemini 4 Neon", "xhigh"),
            ["medium", "high"],
        )

    def test_effort_cycling_3_tiers(self) -> None:
        self.assertEqual(app_shortcut._next_effort("Gemini 4 Carbon", "high"), "medium")
        self.assertEqual(app_shortcut._next_effort("Claude Opus 5.5", "low"), "medium")
        self.assertEqual(app_shortcut._next_effort("Claude Opus 5.5", "high"), "medium")

    def test_effort_cycling_first_press_toggles_medium_and_high(self) -> None:
        # Formerly 4-tier model
        self.assertEqual(app_shortcut._next_effort("Gemini 4 Neon", "low", first_press=True), "medium")
        self.assertEqual(app_shortcut._next_effort("Gemini 4 Neon", "medium", first_press=True), "high")
        self.assertEqual(app_shortcut._next_effort("Gemini 4 Neon", "high", first_press=True), "medium")
        self.assertEqual(app_shortcut._next_effort("Gemini 4 Neon", "xhigh", first_press=True), "medium")
        # Formerly 3-tier models
        self.assertEqual(app_shortcut._next_effort("Gemini 4 Carbon", "low", first_press=True), "medium")
        self.assertEqual(app_shortcut._next_effort("Gemini 4 Carbon", "medium", first_press=True), "high")
        self.assertEqual(app_shortcut._next_effort("Gemini 4 Carbon", "high", first_press=True), "medium")
        self.assertEqual(app_shortcut._next_effort("Claude Opus 5.5", "low", first_press=True), "medium")
        self.assertEqual(app_shortcut._next_effort("Claude Opus 5.5", "medium", first_press=True), "high")
        self.assertEqual(app_shortcut._next_effort("Claude Opus 5.5", "high", first_press=True), "medium")

    def test_run_agy_cycle_effort_standalone_uses_overlay(self) -> None:
        class DummyWindow:
            def __init__(self, screen: str) -> None:
                self.id = 42
                self.destroyed = False
                self.screen = screen
                self.written: list[str] = []
                self.keys: list[str] = []

            def as_text(self, as_ansi: bool = False) -> str:
                return self.screen

            def write_to_child(self, text: str) -> None:
                self.written.append(text)

            def send_key(self, key: str) -> None:
                self.keys.append(key)

        class DummyOverlay:
            def __init__(self, oid: int = 900) -> None:
                self.id = oid
                self.destroyed = False
                self.keys: list[str] = []

            def send_key(self, key: str) -> None:
                self.keys.append(key)

        class DummyBoss:
            def __init__(self, overlay: DummyOverlay) -> None:
                self.window_id_map: dict[int, object] = {}
                self.calls: list[tuple[str, list[str]]] = []
                self.callbacks: list[object] = []
                self.overlay = overlay

            def run_kitten_with_metadata(
                self, kitten: str, args: list[str], custom_callback=None, **_kwargs
            ):
                self.calls.append((kitten, args))
                self.callbacks.append(custom_callback)
                self.window_id_map[self.overlay.id] = self.overlay
                return self.overlay

        def make_screen(effort: str) -> str:
            return (
                "──────────────────────────────────────────────────────────────────────────────────────\n"
                ">\n"
                "──────────────────────────────────────────────────────────────────────────────────────\n"
                f"[default]  ─7%──────────────────────|──────────────────────1M─  Gemini 4 Neon ({effort})\n"
            )

        fast_data_types = types.ModuleType("kitty.fast_data_types")
        fast_data_types.add_timer = lambda *_args, **_kwargs: 1
        fast_data_types.remove_timer = lambda *_args, **_kwargs: None
        kitty_pkg = types.ModuleType("kitty")
        kitty_pkg.fast_data_types = fast_data_types

        overlay = DummyOverlay()
        boss = DummyBoss(overlay)
        win = DummyWindow(make_screen("high"))
        boss.window_id_map[win.id] = win

        with (
            patch.dict(sys.modules, {"kitty": kitty_pkg, "kitty.fast_data_types": fast_data_types}),
            patch.object(app_shortcut, "_matches_foreground_app", return_value=True),
        ):
            # 1st press from high -> opens overlay preselecting medium (index 0)
            app_shortcut._run_agy_cycle_effort(boss, win, {"agy"}, "shift+tab")
            self.assertEqual(boss.calls, [("effort_overlay.py", ["medium,high", "0"])])

            # Pressing Shift+Tab while overlay is open forwards shift+tab to overlay
            app_shortcut._run_agy_cycle_effort(boss, win, {"agy"}, "shift+tab")
            self.assertEqual(overlay.keys, ["shift+tab"])

            # Confirming medium writes /effort medium + Enter
            cb = boss.callbacks[-1]
            cb({"effort": "medium"}, win.id, boss)
            self.assertEqual(win.written, ["/effort medium"])
            self.assertEqual(win.keys, ["enter"])

            # Cancelling (None) or picking already-active effort writes nothing
            win.written.clear()
            win.keys.clear()
            app_shortcut._run_agy_cycle_effort(boss, win, {"agy"}, "shift+tab")
            cb2 = boss.callbacks[-1]
            cb2(None, win.id, boss)
            self.assertEqual(win.written, [])

            win.screen = make_screen("medium")
            app_shortcut._run_agy_cycle_effort(boss, win, {"agy"}, "shift+tab")
            # Optimistic cache still has medium, so preselected is high (index 2); choosing medium is a no-op
            cb3 = boss.callbacks[-1]
            cb3({"effort": "medium"}, win.id, boss)
            self.assertEqual(win.written, [])

    def test_run_agy_cycle_effort_orchestrator_preselects_medium_high_toggle(self) -> None:
        class DummyWindow:
            def __init__(self, screen: str) -> None:
                self.id = 77
                self.screen = screen

            def as_text(self, as_ansi: bool = False) -> str:
                return self.screen

        class DummyOverlay:
            id = 999
            destroyed = False

        class DummyBoss:
            def __init__(self) -> None:
                self.window_id_map: dict[int, object] = {}
                self.calls: list[tuple[str, list[str]]] = []

            def run_kitten_with_metadata(self, kitten: str, args: list[str], **_kwargs):
                self.calls.append((kitten, args))
                return DummyOverlay()

        def make_orch_screen(effort: str) -> str:
            return (
                "──────────────────────────────────────────────────────────────────────────────────────\n"
                ">\n"
                "──────────────────────────────────────────────────────────────────────────────────────\n"
                f"[default]  ─7%──────────────────────|──────────────────────1M─  Orchestrator (Neon/Hydrogen) ({effort})\n"
            )

        boss_high = DummyBoss()
        app_shortcut._run_agy_cycle_effort(boss_high, DummyWindow(make_orch_screen("high/high")), {"agy"}, "shift+tab")
        self.assertEqual(boss_high.calls, [("effort_overlay.py", ["medium,high/medium,high", "0"])])

        boss_med = DummyBoss()
        app_shortcut._run_agy_cycle_effort(boss_med, DummyWindow(make_orch_screen("medium/medium")), {"agy"}, "shift+tab")
        self.assertEqual(boss_med.calls, [("effort_overlay.py", ["medium,high/medium,high", "1"])])

        boss_split = DummyBoss()
        app_shortcut._run_agy_cycle_effort(boss_split, DummyWindow(make_orch_screen("high/medium")), {"agy"}, "shift+tab")
        self.assertEqual(boss_split.calls, [("effort_overlay.py", ["medium,high/medium,high", "2"])])

    def test_orchestrator_effort_preset_helpers(self) -> None:
        self.assertEqual(
            app_shortcut._orchestrator_effort_levels("Orchestrator (Neon/Hydrogen)", "high"),
            ["medium", "high/medium", "high"],
        )
        self.assertEqual(
            app_shortcut._orchestrator_effort_levels("Orchestrator (Opus/Sonnet)", "high"),
            ["medium", "high/medium", "high"],
        )

        levels_4 = app_shortcut._orchestrator_effort_levels("Orchestrator (Neon/Hydrogen)", "high")
        self.assertEqual(app_shortcut._orchestrator_current_level("high", "medium", levels_4), "high/medium")
        self.assertEqual(app_shortcut._orchestrator_current_level("high", "high", levels_4), "high")
        self.assertEqual(app_shortcut._orchestrator_current_level("medium", "medium", levels_4), "medium")

        self.assertEqual(app_shortcut._parse_orchestrator_effort_choice("high/medium"), ("high", "medium"))
        self.assertEqual(app_shortcut._parse_orchestrator_effort_choice("HIGH / Medium"), ("high", "medium"))
        self.assertEqual(app_shortcut._parse_orchestrator_effort_choice("high"), ("high", "high"))

        # Neon/Hydrogen
        self.assertEqual(app_shortcut._next_orchestrator_effort("Orchestrator (Neon/Hydrogen)", "low", "low"), "medium")
        self.assertEqual(app_shortcut._next_orchestrator_effort("Orchestrator (Neon/Hydrogen)", "medium", "medium"), "high/medium")
        self.assertEqual(app_shortcut._next_orchestrator_effort("Orchestrator (Neon/Hydrogen)", "high", "medium"), "high")
        self.assertEqual(app_shortcut._next_orchestrator_effort("Orchestrator (Neon/Hydrogen)", "high", "high"), "medium")
        self.assertEqual(app_shortcut._next_orchestrator_effort("Orchestrator (Neon/Hydrogen)", "xhigh", "xhigh"), "medium")
        self.assertEqual(app_shortcut._next_orchestrator_effort("Orchestrator (Neon/Hydrogen)", "high", "high", first_press=True), "medium")
        self.assertEqual(app_shortcut._next_orchestrator_effort("Orchestrator (Neon/Hydrogen)", "medium", "medium", first_press=True), "high/medium")
        self.assertEqual(app_shortcut._next_orchestrator_effort("Orchestrator (Neon/Hydrogen)", "high", "medium", first_press=True), "high")

        # Opus/Sonnet
        self.assertEqual(app_shortcut._next_orchestrator_effort("Orchestrator (Opus/Sonnet)", "medium", "medium"), "high/medium")
        self.assertEqual(app_shortcut._next_orchestrator_effort("Orchestrator (Opus/Sonnet)", "high", "medium"), "high")
        self.assertEqual(app_shortcut._next_orchestrator_effort("Orchestrator (Opus/Sonnet)", "high", "high"), "medium")
        self.assertEqual(app_shortcut._next_orchestrator_effort("Orchestrator (Opus/Sonnet)", "high", "high", first_press=True), "medium")
        self.assertEqual(app_shortcut._next_orchestrator_effort("Orchestrator (Opus/Sonnet)", "medium", "medium", first_press=True), "high/medium")
        self.assertEqual(app_shortcut._next_orchestrator_effort("Orchestrator (Opus/Sonnet)", "high", "medium", first_press=True), "high")

    def test_orchestrator_statusline_parsing(self) -> None:
        custom_orch = (
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            ">\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "[default]  ─7%──────────────────────|──────────────────────1M─  Orchestrator (Neon)\n"
        )
        self.assertEqual(
            app_shortcut._parse_agy_status(custom_orch),
            {"mode": "default", "model": "Orchestrator (Neon)"},
        )

        builtin_orch = (
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            ">\n"
            "────────────────────────────────────────────────────────────────────── ctx 40.6k/1M ──\n"
            "esc to cancel                                                     Orchestrator (Neon)\n"
        )
        self.assertEqual(
            app_shortcut._parse_agy_status(builtin_orch),
            {"mode": "default", "model": "Orchestrator (Neon)"},
        )

    def test_model_cycling(self) -> None:
        models = ["Gemini Neon", "Gemini Helium", "Orchestrator"]
        self.assertEqual(list(app_shortcut._DEFAULT_MODEL_CYCLE), models)
        self.assertEqual(model_overlay._DEFAULT_MODELS, models)
        self.assertEqual(app_shortcut._next_model("Gemini Neon", models), "Gemini Helium")
        self.assertEqual(app_shortcut._next_model("Gemini Helium", models), "Orchestrator")
        self.assertEqual(app_shortcut._next_model("Orchestrator", models), "Gemini Neon")
        self.assertEqual(app_shortcut._next_model("Orchestrator (Neon)", models), "Gemini Neon")
        self.assertEqual(app_shortcut._next_model("Claude Opus 5.5", models), "Gemini Neon")

    def test_manual_stash_toggle(self) -> None:
        # 1. Stash non-empty draft
        self.assertEqual(app_shortcut._compute_stash_toggle("draft A", ""), ("draft A", ""))
        # 2. Unstash back into empty prompt
        self.assertEqual(app_shortcut._compute_stash_toggle("", "draft A"), ("", "draft A"))
        # 3. Swap draft B with stashed draft A
        self.assertEqual(
            app_shortcut._compute_stash_toggle("draft B", "draft A"),
            ("draft B", "draft A"),
        )
        # 4. Both empty -> no-op (caller forwards fallback key)
        self.assertEqual(app_shortcut._compute_stash_toggle("", ""), ("", ""))

    def test_orchestrator_custom_statusline_with_effort(self) -> None:
        for label, effort, expected in (
            ("Orchestrator (Neon)", "high", {"mode": "default", "model": "Orchestrator (Neon)", "effort": "high"}),
            ("Orchestrator (Neon)", "xhigh", {"mode": "default", "model": "Orchestrator (Neon)", "effort": "xhigh"}),
            ("Orchestrator (Neon/Hydrogen)", "high", {"mode": "default", "model": "Orchestrator (Neon/Hydrogen)", "effort": "high"}),
            ("Orchestrator (Opus/Sonnet)", "medium", {"mode": "default", "model": "Orchestrator (Opus/Sonnet)", "effort": "medium"}),
            (
                "Orchestrator (Neon/Hydrogen)",
                "medium/medium",
                {"mode": "default", "model": "Orchestrator (Neon/Hydrogen)", "effort": "medium", "executor_effort": "medium"},
            ),
            (
                "Orchestrator (Neon/Hydrogen)",
                "xhigh/medium",
                {"mode": "default", "model": "Orchestrator (Neon/Hydrogen)", "effort": "xhigh", "executor_effort": "medium"},
            ),
        ):
            screen = (
                "──────────────────────────────────────────────────────────────────────────────────────\n"
                ">\n"
                "──────────────────────────────────────────────────────────────────────────────────────\n"
                f"[default]  ─7%──────────────────────|──────────────────────1M─  {label} ({effort})\n"
            )
            self.assertEqual(app_shortcut._parse_agy_status(screen), expected)

    def test_orchestrator_effort_levels_and_settings_fallback(self) -> None:
        self.assertEqual(
            app_shortcut._effort_levels_for_model("Orchestrator (Opus/Hydrogen)", "high"),
            ["medium", "high"],
        )
        self.assertEqual(
            app_shortcut._effort_levels_for_model("Orchestrator (Neon/Hydrogen)", "high"),
            ["medium", "high"],
        )
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "settings.json"
            sp.write_text(
                json.dumps(
                    {
                        "orchestrator": {
                            "planner": "Gemini 4 Neon (XHigh)",
                            "executor": "Gemini 4 Hydrogen (Medium)",
                        }
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                app_shortcut._read_orchestrator_effort("Orchestrator (Neon/Hydrogen)", sp),
                "xhigh",
            )
            self.assertEqual(
                app_shortcut._read_orchestrator_effort("Orchestrator (Carbon)", sp),
                "xhigh",
            )
            self.assertEqual(
                app_shortcut._read_orchestrator_effort("Orchestrator (Neon/Hydrogen)", sp, role="executor"),
                "medium",
            )

    def test_orchestrator_role_model_and_effort_clamping(self) -> None:
        self.assertEqual(
            app_shortcut._orchestrator_role_model("Orchestrator (Neon/Carbon)", "planner"),
            "Neon",
        )
        self.assertEqual(
            app_shortcut._orchestrator_role_model("Orchestrator (Neon/Carbon)", "executor"),
            "Carbon",
        )
        self.assertEqual(
            app_shortcut._clamp_effort_for_model("Gemini 4 Neon", "xhigh"),
            "high",
        )
        self.assertEqual(
            app_shortcut._clamp_effort_for_model("Gemini 4 Neon", "low"),
            "medium",
        )
        self.assertEqual(
            app_shortcut._clamp_effort_for_model("Gemini 4 Carbon", "xhigh"),
            "high",
        )
        self.assertEqual(
            app_shortcut._clamp_effort_for_model("Claude Opus 5.5", "xhigh"),
            "high",
        )
        self.assertEqual(
            app_shortcut._clamp_effort_for_model("Gemini 4 Carbon", "medium"),
            "medium",
        )

    def test_run_agy_cycle_model_uses_overlay(self) -> None:
        class DummyWindow:
            def __init__(self, screen: str) -> None:
                self.id = 55
                self.destroyed = False
                self.screen = screen
                self.written: list[str] = []
                self.keys: list[str] = []

            def as_text(self, as_ansi: bool = False) -> str:
                return self.screen

            def write_to_child(self, text: str) -> None:
                self.written.append(text)

            def send_key(self, key: str) -> None:
                self.keys.append(key)

        class DummyOverlay:
            def __init__(self, oid: int = 901) -> None:
                self.id = oid
                self.destroyed = False
                self.keys: list[str] = []

            def send_key(self, key: str) -> None:
                self.keys.append(key)

        class DummyBoss:
            def __init__(self, overlay: DummyOverlay) -> None:
                self.window_id_map: dict[int, object] = {}
                self.calls: list[tuple[str, list[str]]] = []
                self.callbacks: list[object] = []
                self.overlay = overlay

            def run_kitten_with_metadata(
                self, kitten: str, args: list[str], custom_callback=None, **_kwargs
            ):
                self.calls.append((kitten, args))
                self.callbacks.append(custom_callback)
                self.window_id_map[self.overlay.id] = self.overlay
                return self.overlay

        screen = (
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            ">\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "[default]  ─7%──────────────────────|──────────────────────1M─  Gemini Neon (medium)\n"
        )
        models = ["Gemini Neon", "Gemini Helium", "Orchestrator"]

        fast_data_types = types.ModuleType("kitty.fast_data_types")
        fast_data_types.add_timer = lambda *_args, **_kwargs: 1
        fast_data_types.remove_timer = lambda *_args, **_kwargs: None
        kitty_pkg = types.ModuleType("kitty")
        kitty_pkg.fast_data_types = fast_data_types

        overlay = DummyOverlay()
        boss = DummyBoss(overlay)
        win = DummyWindow(screen)
        boss.window_id_map[win.id] = win

        with (
            patch.dict(sys.modules, {"kitty": kitty_pkg, "kitty.fast_data_types": fast_data_types}),
            patch.object(app_shortcut, "_matches_foreground_app", return_value=True),
        ):
            # 1st press on Gemini Neon -> opens overlay preselecting Gemini Helium (index 1)
            app_shortcut._run_agy_cycle_model(boss, win, {"agy"}, "ctrl+p", models)
            self.assertEqual(
                boss.calls,
                [("model_overlay.py", ["Gemini Neon|Gemini Helium|Orchestrator", "1"])],
            )

            # Pressing Ctrl+P while overlay is open forwards ctrl+p to overlay
            app_shortcut._run_agy_cycle_model(boss, win, {"agy"}, "ctrl+p", models)
            self.assertEqual(overlay.keys, ["ctrl+p"])

            # Cancelling writes nothing
            cb = boss.callbacks[-1]
            cb(None, win.id, boss)
            self.assertEqual(win.written, [])

            # Choosing current model (Gemini Neon) writes nothing
            app_shortcut._run_agy_cycle_model(boss, win, {"agy"}, "ctrl+p", models)
            cb2 = boss.callbacks[-1]
            cb2({"model": "Gemini Neon"}, win.id, boss)
            self.assertEqual(win.written, [])

            # Confirming Orchestrator opens /model picker via _apply_model_selection
            app_shortcut._run_agy_cycle_model(boss, win, {"agy"}, "ctrl+p", models)
            cb3 = boss.callbacks[-1]
            with patch.object(app_shortcut, "_apply_model_selection") as apply_mock:
                cb3({"model": "Orchestrator"}, win.id, boss)
                apply_mock.assert_called_once_with(boss, win, {"agy"}, "Orchestrator")

    def test_is_orchestrator_model_and_step_direction(self) -> None:
        self.assertTrue(app_shortcut._is_orchestrator_model("Orchestrator"))
        self.assertTrue(app_shortcut._is_orchestrator_model("Orchestrator (Neon)"))
        self.assertFalse(app_shortcut._is_orchestrator_model("Gemini 4 Neon"))

        self.assertEqual(app_shortcut._effort_step_direction("low", "xhigh"), "right")
        self.assertEqual(app_shortcut._effort_step_direction("xhigh", "low"), "left")
        self.assertIsNone(app_shortcut._effort_step_direction("high", "high"))

    def test_parse_focused_planner_effort(self) -> None:
        single_line = (
            "  Planner      Gemini 4 Neon         1 of 3     Effort   ◂   ●━━━━━━━●━━━━━━━◉───────○   ▸   [high]\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3     Effort       ●━━━━━━━◉───────○───────○       medium\n"
        )
        self.assertEqual(app_shortcut._parse_focused_planner_effort(single_line), "high")

        wrapped = (
            "  Planner      Gemini 4 Neon         1 of 3\n"
            "  Effort   ◂   ●━━━━━━━●━━━━━━━●━━━━━━━◉   ▸   [xhigh]\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3     Effort       ●━━━━━━━◉───────○───────○       medium\n"
        )
        self.assertEqual(app_shortcut._parse_focused_planner_effort(wrapped), "xhigh")

        unfocused = (
            "  Planner      Gemini 4 Neon         1 of 3     Effort       ●━━━━━━━●━━━━━━━◉───────○       high\n"
            "▸ Executor     Gemini 4 Hydrogen     1 of 3     Effort   ◂   ●━━━━━━━◉───────○───────○   ▸   [medium]\n"
        )
        self.assertIsNone(app_shortcut._parse_focused_planner_effort(unfocused))

    def test_parse_focused_executor_effort(self) -> None:
        single_line = (
            "  Planner      Gemini 4 Neon         1 of 3     Effort       ●━━━━━━━●━━━━━━━◉───────○       high\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3     Effort   ◂   ●━━━━━━━◉───────○───────○   ▸   [medium]\n"
            "Keyboard: ↑/↓ Navigate  ←/→ Executor  tab Next Field  enter Select  esc Go Back\n"
        )
        self.assertEqual(app_shortcut._parse_focused_executor_effort(single_line), "medium")

        wrapped = (
            "  Planner      Gemini 4 Neon         1 of 3     Effort       ●━━━━━━━●━━━━━━━◉───────○       high\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3\n"
            "  Effort   ◂   ●━━━━━━━●━━━━━━━●━━━━━━━◉   ▸   [xhigh]\n"
            "Keyboard: ↑/↓ Navigate  ←/→ Executor  tab Next Field  enter Select  esc Go Back\n"
        )
        self.assertEqual(app_shortcut._parse_focused_executor_effort(wrapped), "xhigh")

        unfocused = (
            "▸ Planner      Gemini 4 Neon         1 of 3     Effort   ◂   ●━━━━━━━●━━━━━━━◉───────○   ▸   [high]\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3     Effort       ●━━━━━━━◉───────○───────○       medium\n"
            "Keyboard: ↑/↓ Navigate  ←/→ Planner  tab Next Field  enter Select  esc Go Back\n"
        )
        self.assertIsNone(app_shortcut._parse_focused_executor_effort(unfocused))

    def test_apply_orchestrator_effort_steps_planner_and_executor(self) -> None:
        class DummyWindow:
            def __init__(self, screens: list[str]) -> None:
                self.id = 88
                self.destroyed = False
                self.screens = screens
                self.screen_idx = 0
                self.written: list[str] = []
                self.keys: list[str] = []
                self.pasted: list[str] = []

            def as_text(self, as_ansi: bool = False) -> str:
                return self.screens[self.screen_idx]

            def write_to_child(self, text: str) -> None:
                self.written.append(text)

            def send_key(self, key: str) -> None:
                self.keys.append(key)

            def paste_text(self, text: str) -> None:
                self.pasted.append(text)

        class DummyBoss:
            def __init__(self) -> None:
                self.window_id_map: dict[int, object] = {}

        prompt_with_draft = (
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "> keep this draft\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "[default]  ─7%──────────────────────|──────────────────────1M─  Orchestrator (Neon/Hydrogen) (high/medium)\n"
        )
        prompt_empty = (
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            ">\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
        )
        picker_orch = (
            "Switch Model\n"
            "  Search:\n"
            "> Orchestrator (current)\n"
            "  Planner      Gemini 4 Neon         1 of 3     Effort       ●━━━━━━━●━━━━━━━◉───────○       high\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3     Effort       ●━━━━━━━◉───────○───────○       medium\n"
        )
        planner_effort_high = (
            "Switch Model\n"
            "  Planner      Gemini 4 Neon         1 of 3     Effort   ◂   ●━━━━━━━●━━━━━━━◉───────○   ▸   [high]\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3     Effort       ●━━━━━━━◉───────○───────○       medium\n"
        )
        planner_effort_xhigh = (
            "Switch Model\n"
            "  Planner      Gemini 4 Neon         1 of 3     Effort   ◂   ●━━━━━━━●━━━━━━━●━━━━━━━◉   ▸   [xhigh]\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3     Effort       ●━━━━━━━◉───────○───────○       medium\n"
        )
        executor_model_focused = (
            "Switch Model\n"
            "  Planner      Gemini 4 Neon         1 of 3     Effort       ●━━━━━━━●━━━━━━━●━━━━━━━◉       xhigh\n"
            "▸ Executor   ◂ [Gemini 4 Hydrogen] ▸ 1 of 3     Effort       ●━━━━━━━◉───────○───────○       medium\n"
        )
        executor_effort_med = (
            "Switch Model\n"
            "  Planner      Gemini 4 Neon         1 of 3     Effort       ●━━━━━━━●━━━━━━━●━━━━━━━◉       xhigh\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3     Effort   ◂   ●━━━━━━━◉───────○───────○   ▸   [medium]\n"
            "Keyboard: ↑/↓ Navigate  ←/→ Executor  tab Next Field  enter Select  esc Go Back\n"
        )
        executor_effort_high = (
            "Switch Model\n"
            "  Planner      Gemini 4 Neon         1 of 3     Effort       ●━━━━━━━●━━━━━━━●━━━━━━━◉       xhigh\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3     Effort   ◂   ●━━━━━━━●━━━━━━━◉───────○   ▸   [high]\n"
            "Keyboard: ↑/↓ Navigate  ←/→ Executor  tab Next Field  enter Select  esc Go Back\n"
        )
        executor_effort_xhigh = (
            "Switch Model\n"
            "  Planner      Gemini 4 Neon         1 of 3     Effort       ●━━━━━━━●━━━━━━━●━━━━━━━◉       xhigh\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3     Effort   ◂   ●━━━━━━━●━━━━━━━●━━━━━━━◉   ▸   [xhigh]\n"
            "Keyboard: ↑/↓ Navigate  ←/→ Executor  tab Next Field  enter Select  esc Go Back\n"
        )

        timers: list[object] = []

        def fake_add_timer(cb, *_args, **_kwargs):
            timers.append(cb)
            return len(timers)

        fast_data_types = types.ModuleType("kitty.fast_data_types")
        fast_data_types.add_timer = fake_add_timer
        fast_data_types.remove_timer = lambda *_args, **_kwargs: None
        kitty_pkg = types.ModuleType("kitty")
        kitty_pkg.fast_data_types = fast_data_types

        with (
            patch.dict(sys.modules, {"kitty": kitty_pkg, "kitty.fast_data_types": fast_data_types}),
            patch.object(app_shortcut, "_matches_foreground_app", return_value=True),
        ):
            # Case 1: Full Planner + Executor stepping + Enter + draft restore
            timers.clear()
            boss = DummyBoss()
            win = DummyWindow(
                [
                    prompt_with_draft,      # initial _read_agy_prompt
                    prompt_empty,           # clearing -> cleared
                    picker_orch,            # waiting_picker -> sends tab
                    planner_effort_high,    # waiting_focus -> sends right
                    planner_effort_xhigh,   # stepping (planner done) -> sends tab for executor
                    executor_model_focused, # waiting_executor_focus (left planner) -> sends tab
                    executor_effort_med,    # waiting_executor_focus -> sends right
                    executor_effort_high,   # stepping_executor -> sends right
                    executor_effort_xhigh,  # stepping_executor (done) -> sends enter
                    prompt_empty,           # waiting_return -> pastes draft
                ]
            )
            boss.window_id_map[win.id] = win
            app_shortcut._apply_orchestrator_effort(boss, win, {"agy"}, "shift+tab", "xhigh", "xhigh")
            cb = timers[-1]
            for idx in range(1, len(win.screens)):
                win.screen_idx = idx
                cb(1)
            self.assertEqual(win.written, ["/model"])
            self.assertEqual(
                win.keys,
                ["down", "down", "ctrl+e", "ctrl+u", "enter", "tab", "right", "tab", "tab", "right", "right", "enter"],
            )
            self.assertEqual(win.pasted, ["keep this draft"])

            # Case 2: Planner already at target ('high'), Executor clamped to 'high' (starts at 'medium')
            timers.clear()
            boss2 = DummyBoss()
            win2 = DummyWindow(
                [
                    prompt_empty,
                    picker_orch,
                    planner_effort_high,
                    executor_model_focused,
                    executor_effort_med,
                    executor_effort_high,
                    prompt_empty,
                ]
            )
            boss2.window_id_map[win2.id] = win2
            app_shortcut._apply_orchestrator_effort(boss2, win2, {"agy"}, "shift+tab", "high", "high")
            cb2 = timers[-1]
            for idx in range(1, len(win2.screens)):
                win2.screen_idx = idx
                cb2(2)
            self.assertEqual(win2.keys, ["enter", "tab", "tab", "tab", "right", "enter"])

            # Case 3: Fixed-effort Executor wraps back to Planner Effort -> commits with enter (never escape)
            timers.clear()
            boss3 = DummyBoss()
            executor_no_effort = (
                "Switch Model\n"
                "  Planner      Gemini 4 Neon         1 of 3     Effort       ●━━━━━━━●━━━━━━━●━━━━━━━◉       xhigh\n"
                "▸ Executor   ◂ [Gemini 4 Flash]    ▸ 1 of 3\n"
            )
            win3 = DummyWindow(
                [
                    prompt_empty,
                    picker_orch,
                    planner_effort_high,
                    planner_effort_xhigh,
                    executor_no_effort,
                    planner_effort_xhigh,
                    prompt_empty,
                ]
            )
            boss3.window_id_map[win3.id] = win3
            app_shortcut._apply_orchestrator_effort(boss3, win3, {"agy"}, "shift+tab", "xhigh", "xhigh")
            cb3 = timers[-1]
            for idx in range(1, len(win3.screens)):
                win3.screen_idx = idx
                cb3(3)
            self.assertNotIn("escape", win3.keys)
            self.assertEqual(win3.keys[-1], "enter")

    def test_run_agy_cycle_effort_orchestrator_applies_executor_and_clamps(self) -> None:
        class DummyWindow:
            def __init__(self, screen: str) -> None:
                self.id = 91
                self.destroyed = False
                self.screen = screen

            def as_text(self, as_ansi: bool = False) -> str:
                return self.screen

        class DummyOverlay:
            def __init__(self, oid: int = 998) -> None:
                self.id = oid
                self.destroyed = False

        class DummyBoss:
            def __init__(self) -> None:
                self.window_id_map: dict[int, object] = {}
                self.callbacks: list[object] = []

            def run_kitten_with_metadata(
                self, kitten: str, args: list[str], custom_callback=None, **_kwargs
            ):
                self.callbacks.append(custom_callback)
                return DummyOverlay()

        def make_orch_screen(model_label: str, effort_label: str) -> str:
            return (
                "──────────────────────────────────────────────────────────────────────────────────────\n"
                ">\n"
                "──────────────────────────────────────────────────────────────────────────────────────\n"
                f"[default]  ─7%──────────────────────|──────────────────────1M─  {model_label} ({effort_label})\n"
            )

        with patch.object(app_shortcut, "_matches_foreground_app", return_value=True):
            # Planner already 'high', Executor is 'medium'; choosing 'high' must still run to sync Executor.
            boss = DummyBoss()
            win = DummyWindow(make_orch_screen("Orchestrator (Neon/Hydrogen)", "high/medium"))
            boss.window_id_map[win.id] = win
            app_shortcut._run_agy_cycle_effort(boss, win, {"agy"}, "shift+tab")
            cb = boss.callbacks[-1]
            with patch.object(app_shortcut, "_apply_orchestrator_effort") as apply_mock:
                cb({"effort": "high"}, win.id, boss)
                apply_mock.assert_called_once_with(
                    boss, win, {"agy"}, "shift+tab", "high", executor_target="high"
                )

            # Both already at 'high' -> second confirmation is a no-op (via cache).
            app_shortcut._run_agy_cycle_effort(boss, win, {"agy"}, "shift+tab")
            cb2 = boss.callbacks[-1]
            with patch.object(app_shortcut, "_apply_orchestrator_effort") as apply_mock:
                cb2({"effort": "high"}, win.id, boss)
                apply_mock.assert_not_called()

            # Out-of-range effort 'xhigh' clamps both Planner and Executor to 'high'.
            boss2 = DummyBoss()
            win2 = DummyWindow(make_orch_screen("Orchestrator (Neon/Carbon)", "high/medium"))
            boss2.window_id_map[win2.id] = win2
            app_shortcut._run_agy_cycle_effort(boss2, win2, {"agy"}, "shift+tab")
            cb3 = boss2.callbacks[-1]
            with patch.object(app_shortcut, "_apply_orchestrator_effort") as apply_mock:
                cb3({"effort": "xhigh"}, win2.id, boss2)
                apply_mock.assert_called_once_with(
                    boss2, win2, {"agy"}, "shift+tab", "high", executor_target="high"
                )

            # Split preset 'high/medium' sets Planner 'high' and Executor 'medium'; repeating while cached is a no-op.
            boss3 = DummyBoss()
            win3 = DummyWindow(make_orch_screen("Orchestrator (Neon/Hydrogen)", "medium/medium"))
            boss3.window_id_map[win3.id] = win3
            app_shortcut._run_agy_cycle_effort(boss3, win3, {"agy"}, "shift+tab")
            cb4 = boss3.callbacks[-1]
            with patch.object(app_shortcut, "_apply_orchestrator_effort") as apply_mock:
                cb4({"effort": "high/medium"}, win3.id, boss3)
                apply_mock.assert_called_once_with(
                    boss3, win3, {"agy"}, "shift+tab", "high", executor_target="medium"
                )

            app_shortcut._run_agy_cycle_effort(boss3, win3, {"agy"}, "shift+tab")
            cb5 = boss3.callbacks[-1]
            with patch.object(app_shortcut, "_apply_orchestrator_effort") as apply_mock:
                cb5({"effort": "high/medium"}, win3.id, boss3)
                apply_mock.assert_not_called()

    def test_apply_orchestrator_effort_waits_past_preliminary_loading_frame(self) -> None:
        class DummyWindow:
            def __init__(self, screens: list[str]) -> None:
                self.id = 101
                self.destroyed = False
                self.screens = screens
                self.screen_idx = 0
                self.written: list[str] = []
                self.keys: list[str] = []
                self.pasted: list[str] = []

            def as_text(self, as_ansi: bool = False) -> str:
                return self.screens[self.screen_idx]

            def write_to_child(self, text: str) -> None:
                self.written.append(text)

            def send_key(self, key: str) -> None:
                self.keys.append(key)

            def paste_text(self, text: str) -> None:
                self.pasted.append(text)

        class DummyBoss:
            def __init__(self) -> None:
                self.window_id_map: dict[int, object] = {}

        prompt_empty = (
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            ">\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
        )
        loading_frame = (
            "Switch Model\n"
            "  Search:\n"
            "> Orchestrator      (current)\n"
            "  Planner    [Neon]    Carbon\n"
            "Keyboard: ↑/↓ Navigate  ←/→/tab Planner  enter Select  esc Go Back\n"
        )
        picker_orch = (
            "Switch Model\n"
            "  Search:\n"
            "> Orchestrator      (current)\n"
            "▸ Planner   ◂ [Gemini 4 Neon] ▸      1 of 3    Effort    ●━━━●━━━◉───○    high\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3    Effort    ●━━━●━━━◉───○    high\n"
            "Keyboard: ↑/↓ Navigate  ←/→ Planner  tab Next Field  enter Select  esc Go Back\n"
        )
        planner_effort_high = (
            "Switch Model\n"
            "▸ Planner      Gemini 4 Neon         1 of 3    Effort  ◂ ●━━━●━━━◉───○ ▸ [high]\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3    Effort    ●━━━●━━━◉───○    high\n"
        )
        planner_effort_medium = (
            "Switch Model\n"
            "▸ Planner      Gemini 4 Neon         1 of 3    Effort  ◂ ●━━━◉───○───○ ▸ [medium]\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3    Effort    ●━━━●━━━◉───○    high\n"
        )
        executor_model_focused = (
            "Switch Model\n"
            "  Planner      Gemini 4 Neon         1 of 3    Effort    ●━━━◉───○───○    medium\n"
            "▸ Executor  ◂ [Gemini 4 Hydrogen] ▸  1 of 3    Effort    ●━━━●━━━◉───○    high\n"
        )
        executor_effort_high = (
            "Switch Model\n"
            "  Planner      Gemini 4 Neon         1 of 3    Effort    ●━━━◉───○───○    medium\n"
            "▸ Executor     Gemini 4 Hydrogen     1 of 3    Effort  ◂ ●━━━●━━━◉───○ ▸ [high]\n"
            "Keyboard: ↑/↓ Navigate  ←/→ Executor  tab Next Field  enter Select  esc Go Back\n"
        )
        executor_effort_medium = (
            "Switch Model\n"
            "  Planner      Gemini 4 Neon         1 of 3    Effort    ●━━━◉───○───○    medium\n"
            "▸ Executor     Gemini 4 Hydrogen     1 of 3    Effort  ◂ ●━━━◉───○───○ ▸ [medium]\n"
            "Keyboard: ↑/↓ Navigate  ←/→ Executor  tab Next Field  enter Select  esc Go Back\n"
        )

        timers: list[object] = []

        def fake_add_timer(cb, *_args, **_kwargs):
            timers.append(cb)
            return len(timers)

        fast_data_types = types.ModuleType("kitty.fast_data_types")
        fast_data_types.add_timer = fake_add_timer
        fast_data_types.remove_timer = lambda *_args, **_kwargs: None
        kitty_pkg = types.ModuleType("kitty")
        kitty_pkg.fast_data_types = fast_data_types

        with (
            patch.dict(sys.modules, {"kitty": kitty_pkg, "kitty.fast_data_types": fast_data_types}),
            patch.object(app_shortcut, "_matches_foreground_app", return_value=True),
        ):
            boss = DummyBoss()
            win = DummyWindow(
                [
                    prompt_empty,
                    loading_frame,
                    loading_frame,
                    picker_orch,
                    planner_effort_high,
                    planner_effort_medium,
                    executor_model_focused,
                    executor_effort_high,
                    executor_effort_medium,
                    prompt_empty,
                ]
            )
            boss.window_id_map[win.id] = win
            app_shortcut._apply_orchestrator_effort(boss, win, {"agy"}, "shift+tab", "medium", "medium")
            cb = timers[-1]
            for idx in range(1, len(win.screens)):
                win.screen_idx = idx
                cb(1)
                if idx in (1, 2):
                    self.assertEqual(win.keys, ["enter"])

            self.assertEqual(win.written, ["/model"])
            self.assertNotIn("escape", win.keys)
            self.assertEqual(win.keys, ["enter", "tab", "left", "tab", "tab", "left", "enter"])

    def test_apply_orchestrator_effort_retries_tab_in_waiting_focus(self) -> None:
        class DummyWindow:
            def __init__(self, screens: list[str]) -> None:
                self.id = 102
                self.destroyed = False
                self.screens = screens
                self.screen_idx = 0
                self.written: list[str] = []
                self.keys: list[str] = []

            def as_text(self, as_ansi: bool = False) -> str:
                return self.screens[self.screen_idx]

            def write_to_child(self, text: str) -> None:
                self.written.append(text)

            def send_key(self, key: str) -> None:
                self.keys.append(key)

            def paste_text(self, _text: str) -> None:
                pass

        class DummyBoss:
            def __init__(self) -> None:
                self.window_id_map: dict[int, object] = {}

        prompt_empty = (
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            ">\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
        )
        picker_orch = (
            "Switch Model\n"
            "  Search:\n"
            "> Orchestrator      (current)\n"
            "▸ Planner   ◂ [Gemini 4 Neon] ▸      1 of 3    Effort    ●━━━●━━━◉───○    high\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3    Effort    ●━━━●━━━◉───○    high\n"
        )
        planner_effort_high = (
            "Switch Model\n"
            "▸ Planner      Gemini 4 Neon         1 of 3    Effort  ◂ ●━━━●━━━◉───○ ▸ [high]\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3    Effort    ●━━━●━━━◉───○    high\n"
        )
        planner_effort_medium = (
            "Switch Model\n"
            "▸ Planner      Gemini 4 Neon         1 of 3    Effort  ◂ ●━━━◉───○───○ ▸ [medium]\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3    Effort    ●━━━●━━━◉───○    high\n"
        )
        executor_model_focused = (
            "Switch Model\n"
            "  Planner      Gemini 4 Neon         1 of 3    Effort    ●━━━◉───○───○    medium\n"
            "▸ Executor  ◂ [Gemini 4 Hydrogen] ▸  1 of 3    Effort    ●━━━●━━━◉───○    high\n"
        )
        executor_effort_high = (
            "Switch Model\n"
            "  Planner      Gemini 4 Neon         1 of 3    Effort    ●━━━◉───○───○    medium\n"
            "▸ Executor     Gemini 4 Hydrogen     1 of 3    Effort  ◂ ●━━━●━━━◉───○ ▸ [high]\n"
            "Keyboard: ↑/↓ Navigate  ←/→ Executor  tab Next Field  enter Select  esc Go Back\n"
        )
        executor_effort_medium = (
            "Switch Model\n"
            "  Planner      Gemini 4 Neon         1 of 3    Effort    ●━━━◉───○───○    medium\n"
            "▸ Executor     Gemini 4 Hydrogen     1 of 3    Effort  ◂ ●━━━◉───○───○ ▸ [medium]\n"
            "Keyboard: ↑/↓ Navigate  ←/→ Executor  tab Next Field  enter Select  esc Go Back\n"
        )

        timers: list[object] = []

        def fake_add_timer(cb, *_args, **_kwargs):
            timers.append(cb)
            return len(timers)

        fast_data_types = types.ModuleType("kitty.fast_data_types")
        fast_data_types.add_timer = fake_add_timer
        fast_data_types.remove_timer = lambda *_args, **_kwargs: None
        kitty_pkg = types.ModuleType("kitty")
        kitty_pkg.fast_data_types = fast_data_types

        clock = {"t": 100.0}
        steps = [
            (100.06, picker_orch),
            (100.20, picker_orch),
            (100.45, picker_orch),
            (100.51, planner_effort_high),
            (100.57, planner_effort_medium),
            (100.63, executor_model_focused),
            (100.69, executor_effort_high),
            (100.75, executor_effort_medium),
            (100.81, prompt_empty),
        ]

        with (
            patch.dict(sys.modules, {"kitty": kitty_pkg, "kitty.fast_data_types": fast_data_types}),
            patch.object(app_shortcut, "_matches_foreground_app", return_value=True),
            patch.object(app_shortcut.time, "monotonic", side_effect=lambda: clock["t"]),
        ):
            boss = DummyBoss()
            win = DummyWindow([prompt_empty] + [s for _, s in steps])
            boss.window_id_map[win.id] = win
            app_shortcut._apply_orchestrator_effort(boss, win, {"agy"}, "shift+tab", "medium", "medium")
            cb = timers[-1]
            for idx, (t, _) in enumerate(steps, start=1):
                clock["t"] = t
                win.screen_idx = idx
                cb(1)

            self.assertNotIn("escape", win.keys)
            self.assertEqual(win.keys, ["enter", "tab", "tab", "left", "tab", "tab", "left", "enter"])

    def test_apply_orchestrator_effort_handles_short_pane_without_search_header(self) -> None:
        class DummyWindow:
            def __init__(self, screens: list[str]) -> None:
                self.id = 103
                self.destroyed = False
                self.screens = screens
                self.screen_idx = 0
                self.written: list[str] = []
                self.keys: list[str] = []

            def as_text(self, as_ansi: bool = False) -> str:
                return self.screens[self.screen_idx]

            def write_to_child(self, text: str) -> None:
                self.written.append(text)

            def send_key(self, key: str) -> None:
                self.keys.append(key)

            def paste_text(self, _text: str) -> None:
                pass

        class DummyBoss:
            def __init__(self) -> None:
                self.window_id_map: dict[int, object] = {}

        prompt_empty = (
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            ">\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
        )
        short_picker_no_search = (
            "> Orchestrator      (current)\n"
            "  Planner      Gemini 4 Neon         1 of 3     Effort       ●━━━━━━━●━━━━━━━◉───────○       high\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3     Effort       ●━━━━━━━◉───────○───────○       medium\n"
            "Keyboard: ↑/↓ Navigate  ←/→ Planner  tab Next Field  enter Select  esc Go Back\n"
        )
        planner_effort_high = (
            "  Planner      Gemini 4 Neon         1 of 3     Effort   ◂   ●━━━━━━━●━━━━━━━◉───────○   ▸   [high]\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3     Effort       ●━━━━━━━◉───────○───────○       medium\n"
        )
        planner_effort_medium = (
            "  Planner      Gemini 4 Neon         1 of 3     Effort   ◂   ●━━━━━━━◉───────○───────○   ▸   [medium]\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3     Effort       ●━━━━━━━◉───────○───────○       medium\n"
        )
        executor_model_focused = (
            "  Planner      Gemini 4 Neon         1 of 3     Effort       ●━━━━━━━◉───────○───────○       medium\n"
            "▸ Executor   ◂ [Gemini 4 Hydrogen] ▸ 1 of 3     Effort       ●━━━━━━━◉───────○───────○       medium\n"
        )
        executor_effort_med = (
            "  Planner      Gemini 4 Neon         1 of 3     Effort       ●━━━━━━━◉───────○───────○       medium\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3     Effort   ◂   ●━━━━━━━◉───────○───────○   ▸   [medium]\n"
            "Keyboard: ↑/↓ Navigate  ←/→ Executor  tab Next Field  enter Select  esc Go Back\n"
        )

        timers: list[object] = []

        def fake_add_timer(cb, *_args, **_kwargs):
            timers.append(cb)
            return len(timers)

        fast_data_types = types.ModuleType("kitty.fast_data_types")
        fast_data_types.add_timer = fake_add_timer
        fast_data_types.remove_timer = lambda *_args, **_kwargs: None
        kitty_pkg = types.ModuleType("kitty")
        kitty_pkg.fast_data_types = fast_data_types

        with (
            patch.dict(sys.modules, {"kitty": kitty_pkg, "kitty.fast_data_types": fast_data_types}),
            patch.object(app_shortcut, "_matches_foreground_app", return_value=True),
        ):
            boss = DummyBoss()
            win = DummyWindow(
                [
                    prompt_empty,
                    short_picker_no_search,
                    planner_effort_high,
                    planner_effort_medium,
                    executor_model_focused,
                    executor_effort_med,
                    prompt_empty,
                ]
            )
            boss.window_id_map[win.id] = win
            app_shortcut._apply_orchestrator_effort(boss, win, {"agy"}, "shift+tab", "medium", "medium")
            cb = timers[-1]
            for idx in range(1, len(win.screens)):
                win.screen_idx = idx
                cb(1)

            self.assertNotIn("escape", win.keys)
            self.assertEqual(win.keys, ["enter", "tab", "left", "tab", "tab", "enter"])

    def test_run_agy_cycle_effort_orchestrator_syncs_when_statusline_matches_without_cache(self) -> None:
        class DummyWindow:
            def __init__(self, screen: str) -> None:
                self.id = 104
                self.destroyed = False
                self.screen = screen

            def as_text(self, as_ansi: bool = False) -> str:
                return self.screen

        class DummyOverlay:
            def __init__(self, oid: int = 997) -> None:
                self.id = oid
                self.destroyed = False

        class DummyBoss:
            def __init__(self) -> None:
                self.window_id_map: dict[int, object] = {}
                self.callbacks: list[object] = []

            def run_kitten_with_metadata(
                self, kitten: str, args: list[str], custom_callback=None, **_kwargs
            ):
                self.callbacks.append(custom_callback)
                return DummyOverlay()

        screen = (
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            ">\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "[default]  ─7%──────────────────────|──────────────────────1M─  Orchestrator (Neon/Hydrogen) (high/high)\n"
        )

        with patch.object(app_shortcut, "_matches_foreground_app", return_value=True):
            boss = DummyBoss()
            win = DummyWindow(screen)
            boss.window_id_map[win.id] = win

            # Without optimistic cache, statusline could be stale from another window's settings.json edit.
            app_shortcut._run_agy_cycle_effort(boss, win, {"agy"}, "shift+tab")
            cb = boss.callbacks[-1]
            with patch.object(app_shortcut, "_apply_orchestrator_effort") as apply_mock:
                cb({"effort": "high"}, win.id, boss)
                apply_mock.assert_called_once_with(
                    boss, win, {"agy"}, "shift+tab", "high", executor_target="high"
                )

            # Immediately afterwards, per-window optimistic cache is populated -> confirming same effort is a no-op.
            app_shortcut._run_agy_cycle_effort(boss, win, {"agy"}, "shift+tab")
            cb2 = boss.callbacks[-1]
            with patch.object(app_shortcut, "_apply_orchestrator_effort") as apply_mock:
                cb2({"effort": "high"}, win.id, boss)
                apply_mock.assert_not_called()


class TestStatuslineOrchestratorEffort(unittest.TestCase):
    def _write_settings(self, tmpdir: str, payload: dict) -> Path:
        p = Path(tmpdir) / "settings.json"
        p.write_text(json.dumps(payload), encoding="utf-8")
        return p

    def test_default_high_when_planner_omitted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sp = self._write_settings(
                tmp,
                {"model": "Orchestrator (Neon)", "orchestrator": {"executor": "Gemini 4 Hydrogen (Medium)"}},
            )
            self.assertEqual(statusline.read_orchestrator_effort("Orchestrator (Neon)", sp), "high")
            rendered = statusline.format_model({"display_name": "Orchestrator (Neon)"}, settings_path=sp)
            clean = statusline.ANSI_RE.sub("", rendered)
            self.assertEqual(clean, "Orchestrator (Hydrogen) (medium)")

            sp_empty = self._write_settings(tmp, {"model": "Orchestrator (Neon)"})
            rendered_empty = statusline.format_model({"display_name": "Orchestrator (Neon)"}, settings_path=sp_empty)
            self.assertEqual(statusline.ANSI_RE.sub("", rendered_empty), "Orchestrator (Neon) (high)")

    def test_reads_planner_effort_variants_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sp1 = self._write_settings(tmp, {"orchestrator": {"planner": "Gemini 4 Neon (XHigh)"}})
            self.assertEqual(statusline.read_orchestrator_effort("Orchestrator (Neon)", sp1), "xhigh")
            # The saved planner wins regardless of agy's (fixed) display label.
            self.assertEqual(statusline.read_orchestrator_effort("Orchestrator (Carbon)", sp1), "xhigh")

            sp2 = self._write_settings(tmp, {"orchestrator": {"planner": "gemini-4-neon-low"}})
            self.assertEqual(statusline.read_orchestrator_effort("Orchestrator (Neon)", sp2), "low")

            # Standalone model uses its own effort unchanged.
            standalone = statusline.format_model(
                {"display_name": "Gemini 4 Neon (Medium)", "effort": "medium"},
                settings_path=sp1,
            )
            self.assertEqual(statusline.ANSI_RE.sub("", standalone), "Gemini 4 Neon (medium)")


class TestStatuslinePlannerLabel(unittest.TestCase):
    def test_short_planner_label(self) -> None:
        self.assertEqual(statusline.short_planner_label("Claude Opus 5.5 (Medium)"), "Opus 5.5")
        self.assertEqual(statusline.short_planner_label("Gemini 4 Neon (XHigh)"), "Neon")
        self.assertEqual(statusline.short_planner_label("gemini-4-neon-low"), "neon")

    def test_orchestrator_shows_planner_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "settings.json"
            sp.write_text(
                json.dumps(
                    {
                        "model": "Orchestrator (Neon)",
                        "orchestrator": {"planner": "Claude Opus 5.5 (Medium)", "executor": "Claude Sonnet 5.5 (Medium)"},
                    }
                ),
                encoding="utf-8",
            )
            rendered = statusline.format_model({"display_name": "Orchestrator (Neon)"}, settings_path=sp)
            self.assertEqual(statusline.ANSI_RE.sub("", rendered), "Orchestrator (Opus/Sonnet) (medium/medium)")

            sp.write_text(
                json.dumps(
                    {
                        "model": "Orchestrator (Neon)",
                        "orchestrator": {"planner": "Gemini 4 Neon (Medium)", "executor": "Gemini 4 Hydrogen (Medium)"},
                    }
                ),
                encoding="utf-8",
            )
            rendered = statusline.format_model({"display_name": "Orchestrator (Neon)"}, settings_path=sp)
            self.assertEqual(statusline.ANSI_RE.sub("", rendered), "Orchestrator (Neon/Hydrogen) (medium/medium)")

            sp.write_text(
                json.dumps(
                    {
                        "model": "Orchestrator (Neon)",
                        "orchestrator": {"planner": "Gemini 4 Neon (High)", "executor": "Gemini 4 Hydrogen (Low)"},
                    }
                ),
                encoding="utf-8",
            )
            rendered = statusline.format_model({"display_name": "Orchestrator (Neon)"}, settings_path=sp)
            self.assertEqual(statusline.ANSI_RE.sub("", rendered), "Orchestrator (Neon/Hydrogen) (high/low)")

            sp.write_text(
                json.dumps(
                    {
                        "model": "Orchestrator (Neon)",
                        "orchestrator": {"planner": "Gemini 4 Neon", "executor": "Gemini 4 Hydrogen"},
                    }
                ),
                encoding="utf-8",
            )
            rendered = statusline.format_model({"display_name": "Orchestrator (Neon)"}, settings_path=sp)
            self.assertEqual(statusline.ANSI_RE.sub("", rendered), "Orchestrator (Neon/Hydrogen) (high/medium)")

            sp.write_text(
                json.dumps({"orchestrator": {"planner": "Claude Opus 5.5 (Medium)"}}), encoding="utf-8"
            )
            rendered = statusline.format_model({"display_name": "Orchestrator (Neon)"}, settings_path=sp)
            self.assertEqual(statusline.ANSI_RE.sub("", rendered), "Orchestrator (Opus) (medium)")

    def test_compact_model_label(self) -> None:
        self.assertEqual(statusline.compact_model_label("Claude Opus 5.5 (Medium)"), "Opus")
        self.assertEqual(statusline.compact_model_label("Claude Sonnet 5.5 (Medium)"), "Sonnet")
        self.assertEqual(statusline.compact_model_label("Gemini 4 Hydrogen (Medium)"), "Hydrogen")
        self.assertEqual(statusline.compact_model_label("gemini-4-neon-low"), "neon")


class TestEffortOverlayRendering(unittest.TestCase):
    def test_4_tier_slider_and_constant_width(self) -> None:
        levels = ["low", "medium", "high", "xhigh"]
        expected = [
            "Effort    ◉───────○───────○───────○    low   ",
            "Effort    ●━━━━━━━◉───────○───────○    medium",
            "Effort    ●━━━━━━━●━━━━━━━◉───────○    high  ",
            "Effort    ●━━━━━━━●━━━━━━━●━━━━━━━◉    xhigh ",
        ]
        widths = set()
        for idx, exp in enumerate(expected):
            plain = effort_overlay.render_effort_line(levels, idx, ansi=False)
            self.assertEqual(plain, exp)
            widths.add(len(plain))
            styled = effort_overlay.render_effort_line(levels, idx, ansi=True)
            self.assertIn("\033[", styled)
            self.assertEqual(statusline.ANSI_RE.sub("", styled), exp)
        self.assertEqual(len(widths), 1)

    def test_3_tier_slider(self) -> None:
        levels = ["low", "medium", "high"]
        self.assertEqual(
            effort_overlay.render_effort_line(levels, 1, ansi=False),
            "Effort    ●━━━━━━━◉───────○    medium",
        )
        self.assertEqual(
            effort_overlay.render_effort_line(levels, 2, ansi=False),
            "Effort    ●━━━━━━━●━━━━━━━◉    high  ",
        )

    def test_5_tier_orchestrator_slider_and_constant_width(self) -> None:
        levels = ["low", "medium", "high/medium", "high", "xhigh"]
        expected = [
            "Effort    ◉───────○───────○───────○───────○    low        ",
            "Effort    ●━━━━━━━◉───────○───────○───────○    medium     ",
            "Effort    ●━━━━━━━●━━━━━━━◉───────○───────○    high/medium",
            "Effort    ●━━━━━━━●━━━━━━━●━━━━━━━◉───────○    high       ",
            "Effort    ●━━━━━━━●━━━━━━━●━━━━━━━●━━━━━━━◉    xhigh      ",
        ]
        widths = set()
        for idx, exp in enumerate(expected):
            plain = effort_overlay.render_effort_line(levels, idx, ansi=False)
            self.assertEqual(plain, exp)
            widths.add(len(plain))
            styled = effort_overlay.render_effort_line(levels, idx, ansi=True)
            self.assertIn("\033[", styled)
            self.assertEqual(statusline.ANSI_RE.sub("", styled), exp)
        self.assertEqual(len(widths), 1)

    def test_default_slider_levels(self) -> None:
        self.assertEqual(
            effort_overlay.render_effort_line([], 0, ansi=False),
            "Effort    ◉───────○    medium",
        )


class TestModelOverlayRendering(unittest.TestCase):
    def test_full_line_and_ansi_stripping(self) -> None:
        models = ["Gemini Neon", "Gemini Helium", "Orchestrator"]
        plain = model_overlay.render_model_line(models, 1, ansi=False)
        self.assertEqual(
            plain,
            "Model    ○ Gemini Neon   ◉ Gemini Helium   ○ Orchestrator",
        )
        styled = model_overlay.render_model_line(models, 1, ansi=True)
        self.assertIn("\033[", styled)
        self.assertEqual(statusline.ANSI_RE.sub("", styled), plain)

    def test_compact_fallback_when_narrow(self) -> None:
        models = ["Gemini Neon", "Gemini Helium", "Orchestrator"]
        plain = model_overlay.render_model_line(models, 1, ansi=False, max_cols=40)
        self.assertEqual(plain, "Model    ◂  ◉ Gemini Helium  ▸  (2/3)")
        styled = model_overlay.render_model_line(models, 1, ansi=True, max_cols=40)
        self.assertIn("\033[", styled)
        self.assertEqual(statusline.ANSI_RE.sub("", styled), plain)


class TestAgyWorktreeShortcut(unittest.TestCase):
    def test_run_agy_worktree_launches_tab_and_respects_fallbacks(self) -> None:
        class DummyChild:
            def __init__(self, cwd: str) -> None:
                self.foreground_processes = [
                    {"pid": 123456, "cmdline": ["agy"], "cwd": cwd}
                ]

        class DummyWindow:
            def __init__(self, screen: str, cwd: str) -> None:
                self.id = 77
                self.destroyed = False
                self.screen = screen
                self.cwd_of_child = cwd
                self.child = DummyChild(cwd)
                self.keys: list[str] = []

            def as_text(self, as_ansi: bool = False) -> str:
                return self.screen

            def send_key(self, key: str) -> None:
                self.keys.append(key)

        class DummyOverlay:
            def __init__(self, oid: int = 905) -> None:
                self.id = oid
                self.destroyed = False

        class DummyBoss:
            def __init__(self, overlay: DummyOverlay) -> None:
                self.window_id_map: dict[int, object] = {}
                self.overlay_calls: list[tuple[str, list[str]]] = []
                self.launch_calls: list[tuple[str, ...]] = []
                self.callbacks: list[object] = []
                self.overlay = overlay

            def run_kitten_with_metadata(
                self, kitten: str, args: list[str], custom_callback=None, **_kwargs
            ):
                self.overlay_calls.append((kitten, args))
                self.callbacks.append(custom_callback)
                self.window_id_map[self.overlay.id] = self.overlay
                return self.overlay

            def launch(self, *args: str) -> None:
                self.launch_calls.append(args)

        prompt_screen = (
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            ">\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "[default]  ─7%──────────────────────|──────────────────────1M─  Gemini 4 Neon (medium)\n"
        )
        overlay_screen = "Select a model:\n  > Gemini 4 Neon\nEsc to cancel\n"

        # 1. When prompt is not visible (e.g., overlay open), forwards fallback key
        boss = DummyBoss(DummyOverlay())
        hidden_win = DummyWindow(overlay_screen, "/repo/main")
        app_shortcut._run_agy_worktree(boss, hidden_win, {"agy"}, "alt+w")
        self.assertEqual(hidden_win.keys, ["alt+w"])
        self.assertEqual(boss.overlay_calls, [])

        # 2. When prompt is visible, opens worktree_overlay.py with cwd & PATH
        win = DummyWindow(prompt_screen, "/repo/main")
        with patch.object(app_shortcut, "_read_proc_env_var", return_value="/agy/bin:/usr/bin"):
            app_shortcut._run_agy_worktree(boss, win, {"agy"}, "alt+w")
        self.assertEqual(
            boss.overlay_calls,
            [("worktree_overlay.py", ["/repo/main", "/agy/bin:/usr/bin"])],
        )

        # Duplicate press while overlay is open does not spawn a second overlay
        app_shortcut._run_agy_worktree(boss, win, {"agy"}, "alt+w")
        self.assertEqual(len(boss.overlay_calls), 1)

        # Cancelling (None) or switching in place ("switched") does not call boss.launch
        cb = boss.callbacks[-1]
        cb(None, win.id, boss)
        self.assertEqual(boss.launch_calls, [])

        with patch.object(app_shortcut, "_read_proc_env_var", return_value="/agy/bin:/usr/bin"):
            app_shortcut._run_agy_worktree(boss, win, {"agy"}, "alt+w")
        cb2 = boss.callbacks[-1]
        cb2({"action": "switched", "cwd": "/repo/main", "branch": "feat/a"}, win.id, boss)
        self.assertEqual(boss.launch_calls, [])

        # Launching sibling worktree calls boss.launch with literal args
        with patch.object(app_shortcut, "_read_proc_env_var", return_value="/agy/bin:/usr/bin"):
            app_shortcut._run_agy_worktree(boss, win, {"agy"}, "alt+w")
        cb3 = boss.callbacks[-1]
        cb3(
            {
                "action": "launch",
                "cwd": "/repo/wt-1",
                "branch": "feat/b",
                "path_env": "/agy/bin:/usr/bin",
                "agy_bin": "/agy/bin/agy",
            },
            win.id,
            boss,
        )
        self.assertEqual(
            boss.launch_calls,
            [
                (
                    "--type=tab",
                    f"--source-window=id:{win.id}",
                    "--cwd=/repo/wt-1",
                    "--env=PATH=/agy/bin:/usr/bin",
                    "--",
                    "/agy/bin/agy",
                )
            ],
        )

    def test_run_agy_worktree_defers_launch_with_add_timer_when_available(self) -> None:
        import sys
        import types

        scheduled: list[tuple[object, float, bool]] = []
        fake_kitty = types.ModuleType("kitty")
        fake_fast = types.ModuleType("kitty.fast_data_types")

        def add_timer(cb, interval, repeats):
            scheduled.append((cb, interval, repeats))
            return 1

        fake_fast.add_timer = add_timer
        fake_kitty.fast_data_types = fake_fast

        class DummyChild:
            foreground_processes = [{"pid": 123456, "cmdline": ["agy"], "cwd": "/repo/main"}]

        class DummyWindow:
            id = 88
            destroyed = False
            cwd_of_child = "/repo/main"
            child = DummyChild()

            def as_text(self, as_ansi: bool = False) -> str:
                return (
                    "──────────────────────────────────────────────────────────────────────────────────────\n"
                    ">\n"
                    "──────────────────────────────────────────────────────────────────────────────────────\n"
                )

        class DummyOverlay:
            id = 906
            destroyed = False

        class DummyBoss:
            def __init__(self) -> None:
                self.window_id_map: dict[int, object] = {}
                self.launch_calls: list[tuple[str, ...]] = []
                self.callbacks: list[object] = []

            def run_kitten_with_metadata(self, _kitten, args, custom_callback=None, **_kwargs):
                self.callbacks.append(custom_callback)
                return DummyOverlay()

            def launch(self, *args: str) -> None:
                self.launch_calls.append(args)

        boss = DummyBoss()
        win = DummyWindow()
        with (
            patch.dict(sys.modules, {"kitty": fake_kitty, "kitty.fast_data_types": fake_fast}),
            patch.object(app_shortcut, "_read_proc_env_var", return_value="/agy/bin:/usr/bin"),
        ):
            app_shortcut._run_agy_worktree(boss, win, {"agy"}, "alt+w")
            cb = boss.callbacks[-1]
            cb(
                {
                    "action": "launch",
                    "cwd": "/repo/wt-0",
                    "branch": "feat/c",
                    "path_env": "/agy/bin:/usr/bin",
                    "agy_bin": "/agy/bin/agy",
                },
                win.id,
                boss,
            )

        self.assertEqual(boss.launch_calls, [])
        self.assertEqual(len(scheduled), 1)
        timer_cb, interval, repeats = scheduled[0]
        self.assertEqual(interval, 0.0)
        self.assertFalse(repeats)
        timer_cb(1)
        self.assertEqual(
            boss.launch_calls,
            [
                (
                    "--type=tab",
                    f"--source-window=id:{win.id}",
                    "--cwd=/repo/wt-0",
                    "--env=PATH=/agy/bin:/usr/bin",
                    "--",
                    "/agy/bin/agy",
                )
            ],
        )


class TestAgyOverlayShortcut(unittest.TestCase):
    def test_foreground_app_pid_and_build_overlay_launch_args(self) -> None:
        win = type(
            "Win",
            (),
            {
                "child": type(
                    "Child",
                    (),
                    {
                        "foreground_processes": [
                            {"pid": 0, "cmdline": ["zsh"]},
                            {"pid": 4242, "cmdline": ["/usr/bin/agy"]},
                        ]
                    },
                )()
            },
        )()
        self.assertEqual(app_shortcut._foreground_app_pid(win, {"agy"}), 4242)
        self.assertIsNone(app_shortcut._foreground_app_pid(win, {"omp"}))

        expanded = os.path.expanduser("~/bin/my-overlay")
        with_pid = app_shortcut._build_overlay_launch_args(
            "~/bin/my-overlay", ["--flag", "x"], "/repo", "/bin", 4242, 77
        )
        self.assertEqual(
            with_pid,
            [
                "--type=overlay",
                "--source-window=id:77",
                "--cwd=/repo",
                "--env=PATH=/bin",
                "--env=HYPERAGY_APP_CWD=/repo",
                "--env=HYPERAGY_KITTY_WINDOW_ID=77",
                "--env=HYPERAGY_APP_PID=4242",
                "--",
                expanded,
                "--flag",
                "x",
            ],
        )
        without_pid = app_shortcut._build_overlay_launch_args(
            "/abs/overlay.py", [], "/repo", "/bin", None, 77
        )
        self.assertNotIn("--env=HYPERAGY_APP_PID=", " ".join(without_pid))
        self.assertEqual(without_pid[-2:], ["--", "/abs/overlay.py"])

    def test_run_agy_overlay_respects_prompt_visibility_and_launches(self) -> None:
        class DummyChild:
            def __init__(self, cwd: str) -> None:
                self.foreground_processes = [
                    {"pid": 9876, "cmdline": ["agy"], "cwd": cwd}
                ]

        class DummyWindow:
            def __init__(self, screen: str, cwd: str) -> None:
                self.id = 88
                self.screen = screen
                self.cwd_of_child = cwd
                self.child = DummyChild(cwd)
                self.keys: list[str] = []

            def as_text(self, as_ansi: bool = False) -> str:
                return self.screen

            def send_key(self, key: str) -> None:
                self.keys.append(key)

        class DummyBoss:
            def __init__(self) -> None:
                self.launch_calls: list[tuple[str, ...]] = []

            def launch(self, *args: str) -> None:
                self.launch_calls.append(args)

        prompt_screen = (
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            ">\n"
            "──────────────────────────────────────────────────────────────────────────────────────\n"
            "[default]  ─7%──────────────────────|──────────────────────1M─  Gemini 4 Neon (medium)\n"
        )
        overlay_screen = "Select a model:\n  > Gemini 4 Neon\nEsc to cancel\n"

        boss = DummyBoss()
        hidden_win = DummyWindow(overlay_screen, "/repo/app")
        app_shortcut._run_agy_overlay(boss, hidden_win, {"agy"}, "alt+o", ["/tmp/ov.py"])
        self.assertEqual(hidden_win.keys, ["alt+o"])
        self.assertEqual(boss.launch_calls, [])

        win = DummyWindow(prompt_screen, "/repo/app")
        with patch.object(app_shortcut, "_read_proc_env_var", return_value="/agy/bin:/usr/bin"):
            app_shortcut._run_agy_overlay(
                boss, win, {"agy"}, "alt+o", ["~/ov.py", "--mode", "fast"]
            )
        self.assertEqual(
            boss.launch_calls,
            [
                (
                    "--type=overlay",
                    "--source-window=id:88",
                    "--cwd=/repo/app",
                    "--env=PATH=/agy/bin:/usr/bin",
                    "--env=HYPERAGY_APP_CWD=/repo/app",
                    "--env=HYPERAGY_KITTY_WINDOW_ID=88",
                    "--env=HYPERAGY_APP_PID=9876",
                    "--",
                    os.path.expanduser("~/ov.py"),
                    "--mode",
                    "fast",
                )
            ],
        )


class TestPromptClearingAndModelSelection(unittest.TestCase):
    def _kitty_stubs(self, timers: list[object]):
        def fake_add_timer(cb, *_args, **_kwargs):
            timers.append(cb)
            return len(timers)

        fast_data_types = types.ModuleType("kitty.fast_data_types")
        fast_data_types.add_timer = fake_add_timer
        fast_data_types.remove_timer = lambda *_args, **_kwargs: None
        kitty_pkg = types.ModuleType("kitty")
        kitty_pkg.fast_data_types = fast_data_types
        return {"kitty": kitty_pkg, "kitty.fast_data_types": fast_data_types}

    def _make_prompt(self, lines: list[str], model: str = "Orchestrator (Neon)") -> str:
        body = [f"> {lines[0]}" if lines else ">"]
        for extra in lines[1:]:
            body.append(f"  {extra}" if extra else "")
        return "\n".join(
            [
                "──────────────────────────────────────────────────────────────────────────────────────",
                *body,
                "──────────────────────────────────────────────────────────────────────────────────────",
                f"[default]  ─7%──────────────────────|──────────────────────1M─  {model}",
            ]
        )

    def _make_picker(self, target_model: str) -> str:
        return "\n".join(
            [
                "Switch Model",
                f"  Search: {target_model}",
                f"> {target_model}",
                "Keyboard: ↑/↓ Navigate  enter Select  esc Go Back",
            ]
        )

    def test_clear_prompt_fast_and_fallback_paths(self) -> None:
        class DummyWin:
            def __init__(self) -> None:
                self.keys: list[str] = []
                self.written: list[object] = []

            def send_key(self, key: str) -> None:
                self.keys.append(key)

            def write_to_child(self, data: object) -> None:
                self.written.append(data)

        w1 = DummyWin()
        app_shortcut._clear_prompt(w1, "hello", 1)
        self.assertEqual(w1.keys, ["down", "down", "ctrl+e", "ctrl+u"])
        self.assertEqual(w1.written, [])

        w3 = DummyWin()
        app_shortcut._clear_prompt(w3, "a\nb\nc", 3)
        self.assertEqual(
            w3.keys,
            ["down", "down", "down", "down", "ctrl+e", "ctrl+u", "ctrl+e", "ctrl+u", "ctrl+e", "ctrl+u"],
        )
        self.assertEqual(w3.written, [b"\x7f", b"\x7f"])

        w_fb = DummyWin()
        app_shortcut._clear_prompt(w_fb, "hello", 2, fallback_backspace=True)
        self.assertEqual(w_fb.keys, ["down", "down", "down", "ctrl+e"])
        self.assertEqual(w_fb.written, [b"\x7f" * 11])

    def test_apply_model_selection_long_draining_prompt_does_not_abort_or_spam(self) -> None:
        class DummyWindow:
            def __init__(self, screens: list[str]) -> None:
                self.id = 101
                self.destroyed = False
                self.screens = screens
                self.screen_idx = 0
                self.written: list[object] = []
                self.keys: list[str] = []
                self.pasted: list[str] = []

            def as_text(self, as_ansi: bool = False) -> str:
                return self.screens[self.screen_idx]

            def write_to_child(self, data: object) -> None:
                self.written.append(data)

            def send_key(self, key: str) -> None:
                self.keys.append(key)

            def paste_text(self, text: str) -> None:
                self.pasted.append(text)

        class DummyBoss:
            def __init__(self) -> None:
                self.window_id_map: dict[int, object] = {}

        long_draft = "word " * 100
        screens = [
            self._make_prompt([long_draft]),
            self._make_prompt(["word " * 85]),
            self._make_prompt(["word " * 70]),
            self._make_prompt(["word " * 55]),
            self._make_prompt(["word " * 40]),
            self._make_prompt(["word " * 25]),
            self._make_prompt(["word " * 10]),
            self._make_prompt([]),
            "Switch Model\n  Search:\n> Orchestrator\n",
            self._make_picker("Gemini 4 Neon"),
            self._make_prompt([], model="Gemini 4 Neon (medium)"),
        ]

        timers: list[object] = []
        now_box = [100.0]

        def fake_monotonic() -> float:
            now_box[0] += 0.06
            return now_box[0]

        boss = DummyBoss()
        win = DummyWindow(screens)
        boss.window_id_map[win.id] = win

        with (
            patch.dict(sys.modules, self._kitty_stubs(timers)),
            patch.object(app_shortcut, "_matches_foreground_app", return_value=True),
            patch.object(app_shortcut.time, "monotonic", side_effect=fake_monotonic),
        ):
            app_shortcut._apply_model_selection(boss, win, {"agy"}, "Gemini 4 Neon")
            cb = timers[-1]
            for idx in range(1, len(screens)):
                win.screen_idx = idx
                cb(1)

        self.assertEqual(win.written, ["/model", "Gemini 4 Neon"])
        self.assertEqual(win.keys, ["down", "down", "ctrl+e", "ctrl+u", "enter", "enter"])
        self.assertEqual(win.pasted, [long_draft.rstrip()])
        self.assertNotIn(win.id, getattr(boss, "_app_shortcut_stashes", {}))

    def test_apply_model_selection_tolerates_transient_flicker_during_clearing(self) -> None:
        class DummyWindow:
            def __init__(self, screens: list[str]) -> None:
                self.id = 102
                self.destroyed = False
                self.screens = screens
                self.screen_idx = 0
                self.written: list[object] = []
                self.keys: list[str] = []
                self.pasted: list[str] = []

            def as_text(self, as_ansi: bool = False) -> str:
                return self.screens[self.screen_idx]

            def write_to_child(self, data: object) -> None:
                self.written.append(data)

            def send_key(self, key: str) -> None:
                self.keys.append(key)

            def paste_text(self, text: str) -> None:
                self.pasted.append(text)

        class DummyBoss:
            def __init__(self) -> None:
                self.window_id_map: dict[int, object] = {}

        draft = "keep this draft across flicker"
        screens = [
            self._make_prompt([draft]),
            "rendering...",  # transient vis=False tick during clearing
            self._make_prompt([]),
            "Switch Model\n  Search:\n",
            self._make_picker("Gemini 4 Hydrogen"),
            self._make_prompt([], model="Gemini 4 Hydrogen (medium)"),
        ]

        timers: list[object] = []
        now_box = [200.0]

        def fake_monotonic() -> float:
            now_box[0] += 0.06
            return now_box[0]

        boss = DummyBoss()
        win = DummyWindow(screens)
        boss.window_id_map[win.id] = win

        with (
            patch.dict(sys.modules, self._kitty_stubs(timers)),
            patch.object(app_shortcut, "_matches_foreground_app", return_value=True),
            patch.object(app_shortcut.time, "monotonic", side_effect=fake_monotonic),
        ):
            app_shortcut._apply_model_selection(boss, win, {"agy"}, "Gemini 4 Hydrogen")
            cb = timers[-1]
            for idx in range(1, len(screens)):
                win.screen_idx = idx
                cb(1)

        self.assertEqual(win.written, ["/model", "Gemini 4 Hydrogen"])
        self.assertEqual(win.pasted, [draft])

    def test_apply_model_selection_retries_with_backspace_fallback_when_stalled(self) -> None:
        class DummyWindow:
            def __init__(self, screens: list[str]) -> None:
                self.id = 103
                self.destroyed = False
                self.screens = screens
                self.screen_idx = 0
                self.written: list[object] = []
                self.keys: list[str] = []
                self.pasted: list[str] = []

            def as_text(self, as_ansi: bool = False) -> str:
                return self.screens[self.screen_idx]

            def write_to_child(self, data: object) -> None:
                self.written.append(data)

            def send_key(self, key: str) -> None:
                self.keys.append(key)

            def paste_text(self, text: str) -> None:
                self.pasted.append(text)

        class DummyBoss:
            def __init__(self) -> None:
                self.window_id_map: dict[int, object] = {}

        draft = "stalled draft"
        screens = [
            self._make_prompt([draft]),
            self._make_prompt([draft]),  # +0.10s: stalled, before _CLEAR_RETRY_IDLE_S
            self._make_prompt([draft]),  # +0.30s: stalled >= 0.25s -> triggers fallback_backspace
            self._make_prompt([]),
            "Switch Model\n  Search:\n",
            self._make_picker("Gemini 4 Neon"),
            self._make_prompt([], model="Gemini 4 Neon (medium)"),
        ]

        timers: list[object] = []
        times = iter([10.0, 10.10, 10.30, 10.36, 10.42, 10.48, 10.54])

        boss = DummyBoss()
        win = DummyWindow(screens)
        boss.window_id_map[win.id] = win

        with (
            patch.dict(sys.modules, self._kitty_stubs(timers)),
            patch.object(app_shortcut, "_matches_foreground_app", return_value=True),
            patch.object(app_shortcut.time, "monotonic", side_effect=lambda: next(times)),
        ):
            app_shortcut._apply_model_selection(boss, win, {"agy"}, "Gemini 4 Neon")
            cb = timers[-1]
            for idx in range(1, len(screens)):
                win.screen_idx = idx
                cb(1)

        self.assertEqual(win.written, [b"\x7f" * (len(draft) + 5), "/model", "Gemini 4 Neon"])
        self.assertEqual(win.pasted, [draft])

    def test_retrigger_mid_clear_preserves_full_inherited_draft(self) -> None:
        class DummyWindow:
            def __init__(self, screens: list[str]) -> None:
                self.id = 104
                self.destroyed = False
                self.screens = screens
                self.screen_idx = 0
                self.written: list[object] = []
                self.keys: list[str] = []
                self.pasted: list[str] = []

            def as_text(self, as_ansi: bool = False) -> str:
                return self.screens[self.screen_idx]

            def write_to_child(self, data: object) -> None:
                self.written.append(data)

            def send_key(self, key: str) -> None:
                self.keys.append(key)

            def paste_text(self, text: str) -> None:
                self.pasted.append(text)

        class DummyBoss:
            def __init__(self) -> None:
                self.window_id_map: dict[int, object] = {}

        full_draft = "complete original user prompt"
        truncated_draft = "complete orig"
        screens = [
            self._make_prompt([full_draft]),
            self._make_prompt([truncated_draft]),  # screen during mid-clear re-trigger
            self._make_prompt([]),
            "Switch Model\n  Search:\n",
            self._make_picker("Gemini 4 Hydrogen"),
            self._make_prompt([], model="Gemini 4 Hydrogen (medium)"),
        ]

        timers: list[object] = []
        now_box = [300.0]

        def fake_monotonic() -> float:
            now_box[0] += 0.06
            return now_box[0]

        boss = DummyBoss()
        win = DummyWindow(screens)
        boss.window_id_map[win.id] = win

        with (
            patch.dict(sys.modules, self._kitty_stubs(timers)),
            patch.object(app_shortcut, "_matches_foreground_app", return_value=True),
            patch.object(app_shortcut.time, "monotonic", side_effect=fake_monotonic),
        ):
            app_shortcut._apply_model_selection(boss, win, {"agy"}, "Gemini 4 Neon")
            win.screen_idx = 1
            app_shortcut._apply_model_selection(boss, win, {"agy"}, "Gemini 4 Hydrogen")
            cb = timers[-1]
            for idx in range(2, len(screens)):
                win.screen_idx = idx
                cb(1)

        self.assertEqual(win.pasted, [full_draft])

    def test_waiting_picker_timeout_restores_draft(self) -> None:
        class DummyWindow:
            def __init__(self, screens: list[str]) -> None:
                self.id = 105
                self.destroyed = False
                self.screens = screens
                self.screen_idx = 0
                self.written: list[object] = []
                self.keys: list[str] = []
                self.pasted: list[str] = []

            def as_text(self, as_ansi: bool = False) -> str:
                return self.screens[self.screen_idx]

            def write_to_child(self, data: object) -> None:
                self.written.append(data)

            def send_key(self, key: str) -> None:
                self.keys.append(key)

            def paste_text(self, text: str) -> None:
                self.pasted.append(text)

        class DummyBoss:
            def __init__(self) -> None:
                self.window_id_map: dict[int, object] = {}

        draft = "restore me if picker times out"
        screens = [
            self._make_prompt([draft]),
            self._make_prompt([]),
            self._make_prompt([]),  # picker never opened after >= _MODEL_PICKER_WAIT_S
        ]

        timers: list[object] = []
        times = iter([50.0, 50.06, 52.5])

        boss = DummyBoss()
        win = DummyWindow(screens)
        boss.window_id_map[win.id] = win

        with (
            patch.dict(sys.modules, self._kitty_stubs(timers)),
            patch.object(app_shortcut, "_matches_foreground_app", return_value=True),
            patch.object(app_shortcut.time, "monotonic", side_effect=lambda: next(times)),
        ):
            app_shortcut._apply_model_selection(boss, win, {"agy"}, "Gemini 4 Neon")
            cb = timers[-1]
            win.screen_idx = 1
            cb(1)
            win.screen_idx = 2
            cb(1)

        self.assertEqual(win.pasted, [draft])
        self.assertNotIn(win.id, getattr(boss, "_app_shortcut_stashes", {}))

    def test_waiting_filter_timeout_dismisses_two_step_and_single_step_picker(self) -> None:
        class DummyWindow:
            def __init__(self, screens: list[str]) -> None:
                self.id = 106
                self.destroyed = False
                self.screens = screens
                self.screen_idx = 0
                self.written: list[object] = []
                self.keys: list[str] = []
                self.pasted: list[str] = []

            def as_text(self, as_ansi: bool = False) -> str:
                return self.screens[self.screen_idx]

            def write_to_child(self, data: object) -> None:
                self.written.append(data)

            def send_key(self, key: str) -> None:
                self.keys.append(key)

            def paste_text(self, text: str) -> None:
                self.pasted.append(text)

        class DummyBoss:
            def __init__(self) -> None:
                self.window_id_map: dict[int, object] = {}

        draft = "keep my prompt"
        no_match = (
            "Switch Model\n"
            "  Search: Unknown Model\n"
            "  No models match \"Unknown Model\"\n"
            "Keyboard: esc Clear search\n"
        )
        cleared_picker = (
            "Switch Model\n"
            "  Search:\n"
            "> Orchestrator      (current)\n"
            "Keyboard: ↑/↓ Navigate  enter Select  esc Go Back\n"
        )

        # Case 1: 1st escape only clears search -> sees esc Go Back -> sends 2nd escape
        screens_two_step = [
            self._make_prompt([draft]),
            self._make_prompt([]),
            "Switch Model\n  Search:\n> Orchestrator\n",
            no_match,
            no_match,
            cleared_picker,
            self._make_prompt([]),
        ]
        timers: list[object] = []
        times = iter([10.0, 10.06, 10.12, 10.18, 11.40, 11.46, 11.52])
        boss = DummyBoss()
        win = DummyWindow(screens_two_step)
        boss.window_id_map[win.id] = win
        with (
            patch.dict(sys.modules, self._kitty_stubs(timers)),
            patch.object(app_shortcut, "_matches_foreground_app", return_value=True),
            patch.object(app_shortcut.time, "monotonic", side_effect=lambda: next(times)),
        ):
            app_shortcut._apply_model_selection(boss, win, {"agy"}, "Unknown Model")
            cb = timers[-1]
            for idx in range(1, len(screens_two_step)):
                win.screen_idx = idx
                cb(1)

        self.assertEqual(win.keys.count("escape"), 2)
        self.assertEqual(win.pasted, [draft])
        self.assertNotIn(win.id, getattr(boss, "_app_shortcut_stashes", {}))

        # Case 2: 1st escape returns straight to prompt -> does NOT send a 2nd escape
        screens_one_step = [
            self._make_prompt([draft]),
            self._make_prompt([]),
            "Switch Model\n  Search:\n> Orchestrator\n",
            no_match,
            no_match,
            self._make_prompt([]),
        ]
        timers2: list[object] = []
        times2 = iter([20.0, 20.06, 20.12, 20.18, 21.40, 21.46])
        boss2 = DummyBoss()
        win2 = DummyWindow(screens_one_step)
        boss2.window_id_map[win2.id] = win2
        with (
            patch.dict(sys.modules, self._kitty_stubs(timers2)),
            patch.object(app_shortcut, "_matches_foreground_app", return_value=True),
            patch.object(app_shortcut.time, "monotonic", side_effect=lambda: next(times2)),
        ):
            app_shortcut._apply_model_selection(boss2, win2, {"agy"}, "Unknown Model")
            cb2 = timers2[-1]
            for idx in range(1, len(screens_one_step)):
                win2.screen_idx = idx
                cb2(1)

        self.assertEqual(win2.keys.count("escape"), 1)
        self.assertEqual(win2.pasted, [draft])
        self.assertNotIn(win2.id, getattr(boss2, "_app_shortcut_stashes", {}))

    def test_orchestrator_effort_waiting_filter_timeout_dismisses_two_step_picker(self) -> None:
        class DummyWindow:
            def __init__(self, screens: list[str]) -> None:
                self.id = 107
                self.destroyed = False
                self.screens = screens
                self.screen_idx = 0
                self.written: list[object] = []
                self.keys: list[str] = []
                self.pasted: list[str] = []

            def as_text(self, as_ansi: bool = False) -> str:
                return self.screens[self.screen_idx]

            def write_to_child(self, data: object) -> None:
                self.written.append(data)

            def send_key(self, key: str) -> None:
                self.keys.append(key)

            def paste_text(self, text: str) -> None:
                self.pasted.append(text)

        class DummyBoss:
            def __init__(self) -> None:
                self.window_id_map: dict[int, object] = {}

        draft = "keep orchestrator draft"
        no_orch_match = (
            "Switch Model\n"
            "  Search: Orchestrator\n"
            "  No models match \"Orchestrator\"\n"
            "Keyboard: esc Clear search\n"
        )
        cleared_picker = (
            "Switch Model\n"
            "  Search:\n"
            "> Gemini 4 Neon\n"
            "Keyboard: ↑/↓ Navigate  enter Select  esc Go Back\n"
        )
        screens = [
            self._make_prompt([draft]),
            self._make_prompt([]),
            "Switch Model\n  Search:\n> Gemini 4 Neon\n",
            no_orch_match,
            no_orch_match,
            cleared_picker,
            self._make_prompt([]),
        ]
        timers: list[object] = []
        times = iter([30.0, 30.06, 30.12, 30.18, 31.40, 31.46, 31.52])
        boss = DummyBoss()
        win = DummyWindow(screens)
        boss.window_id_map[win.id] = win
        with (
            patch.dict(sys.modules, self._kitty_stubs(timers)),
            patch.object(app_shortcut, "_matches_foreground_app", return_value=True),
            patch.object(app_shortcut.time, "monotonic", side_effect=lambda: next(times)),
        ):
            app_shortcut._apply_orchestrator_effort(boss, win, {"agy"}, "shift+tab", "medium")
            cb = timers[-1]
            for idx in range(1, len(screens)):
                win.screen_idx = idx
                cb(1)

        self.assertEqual(win.keys.count("escape"), 2)
        self.assertEqual(win.pasted, [draft])
        self.assertNotIn(win.id, getattr(boss, "_app_shortcut_stashes", {}))


class TestSessionOnlyEffortSwitch(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.settings_path = self.root / "settings.json"
        self.effort_dir = self.root / "effort"
        self.env_patcher = patch.dict(
            os.environ,
            {
                "HYPERAGY_SETTINGS_PATH": str(self.settings_path),
                "HYPERAGY_EFFORT_DIR": str(self.effort_dir),
            },
        )
        self.env_patcher.start()
        self.addCleanup(self.env_patcher.stop)

    @staticmethod
    def _kitty_stubs(timers: list[object]) -> dict[str, types.ModuleType]:
        def fake_add_timer(cb, *_args, **_kwargs):
            timers.append(cb)
            return len(timers)

        fast_data_types = types.ModuleType("kitty.fast_data_types")
        fast_data_types.add_timer = fake_add_timer
        fast_data_types.remove_timer = lambda *_args, **_kwargs: None
        kitty_pkg = types.ModuleType("kitty")
        kitty_pkg.fast_data_types = fast_data_types
        return {"kitty": kitty_pkg, "kitty.fast_data_types": fast_data_types}

    @staticmethod
    def _make_prompt(draft_lines: list[str], footer: str = "") -> str:
        body = "\n".join(["> " + draft_lines[0]] + ["  " + ln for ln in draft_lines[1:]]) if draft_lines else ">"
        lines = [
            "──────────────────────────────────────────────────────────────────────────────────────",
            body,
            "──────────────────────────────────────────────────────────────────────────────────────",
        ]
        if footer:
            lines.append(footer)
        return "\n".join(lines) + "\n"

    @staticmethod
    def _make_window(win_id: int, screens: list[str], pid: int, on_key=None, on_write=None):
        class DummyChild:
            def __init__(self, child_pid: int) -> None:
                self.foreground_processes = [{"cmdline": ["agy"], "pid": child_pid}]

        class DummyWindow:
            def __init__(self) -> None:
                self.id = win_id
                self.destroyed = False
                self.child = DummyChild(pid)
                self.screens = screens
                self.screen_idx = 0
                self.written: list[object] = []
                self.keys: list[str] = []
                self.pasted: list[str] = []

            def as_text(self, as_ansi: bool = False) -> str:
                return self.screens[self.screen_idx]

            def write_to_child(self, data: object) -> None:
                self.written.append(data)
                if on_write is not None:
                    on_write(data)

            def send_key(self, key: str) -> None:
                self.keys.append(key)
                if on_key is not None:
                    on_key(key)

            def paste_text(self, text: str) -> None:
                self.pasted.append(text)

        return DummyWindow()

    def test_standalone_effort_restores_settings_with_and_without_draft(self) -> None:
        class DummyBoss:
            def __init__(self) -> None:
                self.window_id_map: dict[int, object] = {}

        initial = {
            "model": "Gemini Neon (High)",
            "colorScheme": "terminal",
            "permissions": {"allow": ["x"]},
        }
        self.settings_path.write_text(json.dumps(initial), encoding="utf-8")
        os.chmod(self.settings_path, 0o600)

        timers: list[object] = []
        clock = {"t": 10.0}

        def mutate_settings(payload: dict) -> None:
            self.settings_path.write_text(json.dumps(payload), encoding="utf-8")
            st = self.settings_path.stat()
            os.utime(self.settings_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

        with (
            patch.dict(sys.modules, self._kitty_stubs(timers)),
            patch.object(app_shortcut, "_matches_foreground_app", return_value=True),
            patch.object(app_shortcut.time, "monotonic", side_effect=lambda: clock["t"]),
        ):
            # Case A: No draft
            boss = DummyBoss()
            win = self._make_window(11, [self._make_prompt([])], pid=4201)
            boss.window_id_map[win.id] = win

            app_shortcut._apply_standalone_effort(
                boss,
                win,
                {"agy"},
                "shift+tab",
                "medium",
                settings_path=self.settings_path,
                effort_dir=self.effort_dir,
            )
            self.assertEqual(win.written, ["/effort medium"])
            self.assertEqual(win.keys, ["enter"])

            # Simulate agy persisting /effort medium to settings.json
            mutate_settings({**initial, "model": "Gemini Neon (Medium)"})
            restore_cb = timers[-1]
            clock["t"] = 10.1
            restore_cb(len(timers))

            restored = json.loads(self.settings_path.read_text(encoding="utf-8"))
            self.assertEqual(restored, initial)
            self.assertEqual(stat.S_IMODE(self.settings_path.stat().st_mode), 0o600)
            self.assertFalse((self.effort_dir / ".settings_baseline.json").exists())

            # Case B: With draft
            timers.clear()
            boss2 = DummyBoss()
            draft = "keep standalone draft"
            win2 = self._make_window(
                12,
                [self._make_prompt([draft]), self._make_prompt([])],
                pid=4202,
            )
            boss2.window_id_map[win2.id] = win2

            app_shortcut._apply_standalone_effort(
                boss2,
                win2,
                {"agy"},
                "shift+tab",
                "low",
                settings_path=self.settings_path,
                effort_dir=self.effort_dir,
            )
            stash_cb = timers[-1]
            win2.screen_idx = 1
            clock["t"] = 10.2
            stash_cb(1)
            self.assertEqual(win2.written, ["/effort low"])

            mutate_settings({**initial, "model": "Gemini Neon (Low)"})
            clock["t"] = 10.8
            stash_cb(1)  # _INSTANT_CMD_GRACE_S elapsed -> pastes draft
            self.assertEqual(win2.pasted, [draft])

            restore_cb2 = timers[-1]
            clock["t"] = 10.9
            restore_cb2(len(timers))
            self.assertEqual(json.loads(self.settings_path.read_text(encoding="utf-8")), initial)
            self.assertFalse((self.effort_dir / ".settings_baseline.json").exists())

    def test_orchestrator_effort_restores_settings_writes_per_pid_and_nudges(self) -> None:
        class DummyBoss:
            def __init__(self) -> None:
                self.window_id_map: dict[int, object] = {}

        initial = {
            "model": "Orchestrator (Neon)",
            "orchestrator": {
                "planner": "Gemini Neon (High)",
                "executor": "Gemini Hydrogen (High)",
            },
            "verbosity": "low",
        }
        self.settings_path.write_text(json.dumps(initial), encoding="utf-8")

        prompt_empty = self._make_prompt([])
        picker_orch = (
            "Switch Model\n"
            "  Search:\n"
            "> Orchestrator (current)\n"
            "  Planner      Gemini 4 Neon         1 of 3     Effort       ●━━━━━━━●━━━━━━━◉───────○       high\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3     Effort       ●━━━━━━━●━━━━━━━◉───────○       high\n"
        )
        planner_high = (
            "Switch Model\n"
            "  Planner      Gemini 4 Neon         1 of 3     Effort   ◂   ●━━━━━━━●━━━━━━━◉───────○   ▸   [high]\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3     Effort       ●━━━━━━━●━━━━━━━◉───────○       high\n"
        )
        planner_med = (
            "Switch Model\n"
            "  Planner      Gemini 4 Neon         1 of 3     Effort   ◂   ●━━━━━━━◉───────○───────○   ▸   [medium]\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3     Effort       ●━━━━━━━●━━━━━━━◉───────○       high\n"
        )
        exec_model = (
            "Switch Model\n"
            "  Planner      Gemini 4 Neon         1 of 3     Effort       ●━━━━━━━◉───────○───────○       medium\n"
            "▸ Executor   ◂ [Gemini 4 Hydrogen] ▸ 1 of 3     Effort       ●━━━━━━━●━━━━━━━◉───────○       high\n"
        )
        exec_high = (
            "Switch Model\n"
            "  Planner      Gemini 4 Neon         1 of 3     Effort       ●━━━━━━━◉───────○───────○       medium\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3     Effort   ◂   ●━━━━━━━●━━━━━━━◉───────○   ▸   [high]\n"
            "Keyboard: ↑/↓ Navigate  ←/→ Executor  tab Next Field  enter Select  esc Go Back\n"
        )
        exec_med = (
            "Switch Model\n"
            "  Planner      Gemini 4 Neon         1 of 3     Effort       ●━━━━━━━◉───────○───────○       medium\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3     Effort   ◂   ●━━━━━━━◉───────○───────○   ▸   [medium]\n"
            "Keyboard: ↑/↓ Navigate  ←/→ Executor  tab Next Field  enter Select  esc Go Back\n"
        )

        screens = [
            prompt_empty,
            picker_orch,
            planner_high,
            planner_med,
            exec_model,
            exec_high,
            exec_med,
            prompt_empty,
        ]
        saw_commit = {"count": 0}

        def on_key(key: str) -> None:
            if key == "enter":
                saw_commit["count"] += 1
                if saw_commit["count"] == 2:
                    mutated = {
                        "model": "Orchestrator (Neon)",
                        "orchestrator": {
                            "planner": "Gemini Neon (Medium)",
                            "executor": "Gemini Hydrogen (Medium)",
                        },
                        "verbosity": "low",
                    }
                    self.settings_path.write_text(json.dumps(mutated), encoding="utf-8")
                    st = self.settings_path.stat()
                    os.utime(self.settings_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

        timers: list[object] = []
        boss = DummyBoss()
        win = self._make_window(21, screens, pid=5101, on_key=on_key)
        boss.window_id_map[win.id] = win

        with (
            patch.dict(sys.modules, self._kitty_stubs(timers)),
            patch.object(app_shortcut, "_matches_foreground_app", return_value=True),
            patch.object(app_shortcut, "_read_proc_starttime", return_value=777001),
            patch.object(app_shortcut, "_nudge_agy_statusline", return_value=True) as nudge_mock,
        ):
            app_shortcut._apply_orchestrator_effort(
                boss,
                win,
                {"agy"},
                "shift+tab",
                "medium",
                "medium",
                settings_path=self.settings_path,
                effort_dir=self.effort_dir,
                model_name="Orchestrator (Neon/Hydrogen)",
            )
            cb = timers[-1]
            for idx in range(1, len(screens)):
                win.screen_idx = idx
                cb(1)

            nudge_mock.assert_called_once_with(5101)

        self.assertEqual(json.loads(self.settings_path.read_text(encoding="utf-8")), initial)
        self.assertFalse((self.effort_dir / ".settings_baseline.json").exists())

        per_pid = json.loads((self.effort_dir / "5101.json").read_text(encoding="utf-8"))
        self.assertEqual(
            per_pid,
            {
                "pid": 5101,
                "startTime": 777001,
                "planner": "Gemini Neon (Medium)",
                "executor": "Gemini Hydrogen (Medium)",
                "plannerEffort": "medium",
                "executorEffort": "medium",
            },
        )

        rendered_5101 = statusline.ANSI_RE.sub(
            "",
            statusline.format_model(
                {"display_name": "Orchestrator (Neon)"},
                settings_path=self.settings_path,
                agy_pid=5101,
                agy_start=777001,
                effort_dir=self.effort_dir,
            ),
        )
        rendered_5102 = statusline.ANSI_RE.sub(
            "",
            statusline.format_model(
                {"display_name": "Orchestrator (Neon)"},
                settings_path=self.settings_path,
                agy_pid=5102,
                agy_start=888002,
                effort_dir=self.effort_dir,
            ),
        )
        self.assertEqual(rendered_5101, "Orchestrator (Neon/Hydrogen) (medium/medium)")
        self.assertEqual(rendered_5102, "Orchestrator (Neon/Hydrogen) (high/high)")

    def test_overlapping_switches_preserve_baseline_and_isolate_pids(self) -> None:
        class DummyBoss:
            def __init__(self) -> None:
                self.window_id_map: dict[int, object] = {}

        initial = {
            "model": "Orchestrator (Neon)",
            "orchestrator": {
                "planner": "Gemini Neon (High)",
                "executor": "Gemini Hydrogen (High)",
            },
        }
        self.settings_path.write_text(json.dumps(initial), encoding="utf-8")

        prompt_empty = self._make_prompt([])
        picker_high = (
            "Switch Model\n"
            "  Search:\n"
            "> Orchestrator (current)\n"
            "  Planner      Gemini 4 Neon         1 of 3     Effort       ●━━━━━━━●━━━━━━━◉───────○       high\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3     Effort       ●━━━━━━━●━━━━━━━◉───────○       high\n"
        )
        p_high = (
            "Switch Model\n"
            "  Planner      Gemini 4 Neon         1 of 3     Effort   ◂   ●━━━━━━━●━━━━━━━◉───────○   ▸   [high]\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3     Effort       ●━━━━━━━●━━━━━━━◉───────○       high\n"
        )
        p_med = (
            "Switch Model\n"
            "  Planner      Gemini 4 Neon         1 of 3     Effort   ◂   ●━━━━━━━◉───────○───────○   ▸   [medium]\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3     Effort       ●━━━━━━━●━━━━━━━◉───────○       high\n"
        )
        p_low = (
            "Switch Model\n"
            "  Planner      Gemini 4 Neon         1 of 3     Effort   ◂   ◉───────○───────○───────○   ▸   [low]\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3     Effort       ●━━━━━━━●━━━━━━━◉───────○       high\n"
        )
        exec_model_med = (
            "Switch Model\n"
            "  Planner      Gemini 4 Neon         1 of 3     Effort       ●━━━━━━━◉───────○───────○       medium\n"
            "▸ Executor   ◂ [Gemini 4 Hydrogen] ▸ 1 of 3     Effort       ●━━━━━━━●━━━━━━━◉───────○       high\n"
        )
        exec_high_med = (
            "Switch Model\n"
            "  Planner      Gemini 4 Neon         1 of 3     Effort       ●━━━━━━━◉───────○───────○       medium\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3     Effort   ◂   ●━━━━━━━●━━━━━━━◉───────○   ▸   [high]\n"
        )
        exec_med = (
            "Switch Model\n"
            "  Planner      Gemini 4 Neon         1 of 3     Effort       ●━━━━━━━◉───────○───────○       medium\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3     Effort   ◂   ●━━━━━━━◉───────○───────○   ▸   [medium]\n"
        )
        exec_model_low = (
            "Switch Model\n"
            "  Planner      Gemini 4 Neon         1 of 3     Effort       ◉───────○───────○───────○       low\n"
            "▸ Executor   ◂ [Gemini 4 Hydrogen] ▸ 1 of 3     Effort       ●━━━━━━━●━━━━━━━◉───────○       high\n"
        )
        exec_high_low = (
            "Switch Model\n"
            "  Planner      Gemini 4 Neon         1 of 3     Effort       ◉───────○───────○───────○       low\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3     Effort   ◂   ●━━━━━━━●━━━━━━━◉───────○   ▸   [high]\n"
        )
        exec_low = (
            "Switch Model\n"
            "  Planner      Gemini 4 Neon         1 of 3     Effort       ◉───────○───────○───────○       low\n"
            "  Executor     Gemini 4 Hydrogen     1 of 3     Effort   ◂   ◉───────○───────○───────○   ▸   [low]\n"
        )

        screens1 = [prompt_empty, picker_high, p_high, p_med, exec_model_med, exec_high_med, exec_med, prompt_empty]
        screens2 = [prompt_empty, picker_high, p_high, p_med, p_low, exec_model_low, exec_high_low, exec_low, prompt_empty]

        commits1 = {"n": 0}
        commits2 = {"n": 0}

        def make_commit_hook(counter: dict[str, int], planner_val: str, exec_val: str):
            def _on_key(key: str) -> None:
                if key == "enter":
                    counter["n"] += 1
                    if counter["n"] == 2:
                        self.settings_path.write_text(
                            json.dumps(
                                {
                                    "model": "Orchestrator (Neon)",
                                    "orchestrator": {"planner": planner_val, "executor": exec_val},
                                }
                            ),
                            encoding="utf-8",
                        )
                        st = self.settings_path.stat()
                        os.utime(self.settings_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
            return _on_key

        timers: list[object] = []
        boss = DummyBoss()
        win1 = self._make_window(31, screens1, pid=6101, on_key=make_commit_hook(commits1, "Gemini Neon (Medium)", "Gemini Hydrogen (Medium)"))
        win2 = self._make_window(32, screens2, pid=6102, on_key=make_commit_hook(commits2, "Gemini Neon (Low)", "Gemini Hydrogen (Low)"))
        boss.window_id_map[win1.id] = win1
        boss.window_id_map[win2.id] = win2

        with (
            patch.dict(sys.modules, self._kitty_stubs(timers)),
            patch.object(app_shortcut, "_matches_foreground_app", return_value=True),
            patch.object(app_shortcut, "_read_proc_starttime", side_effect=lambda p: 1001 if p == 6101 else 1002),
            patch.object(app_shortcut, "_nudge_agy_statusline", return_value=True),
        ):
            app_shortcut._apply_orchestrator_effort(
                boss, win1, {"agy"}, "shift+tab", "medium", "medium",
                settings_path=self.settings_path, effort_dir=self.effort_dir,
            )
            cb1 = timers[-1]
            app_shortcut._apply_orchestrator_effort(
                boss, win2, {"agy"}, "shift+tab", "low", "low",
                settings_path=self.settings_path, effort_dir=self.effort_dir,
            )
            cb2 = timers[-1]

            # Finish win1 while win2 is still active -> settings.json must NOT restore yet
            for idx in range(1, len(screens1)):
                win1.screen_idx = idx
                cb1(1)
            self.assertTrue((self.effort_dir / ".settings_baseline.json").exists())
            mid_settings = json.loads(self.settings_path.read_text(encoding="utf-8"))
            self.assertEqual(mid_settings["orchestrator"]["planner"], "Gemini Neon (Medium)")

            # Finish win2 -> now settings.json restores to High/High and both PIDs have their own effort
            for idx in range(1, len(screens2)):
                win2.screen_idx = idx
                cb2(2)

        self.assertFalse((self.effort_dir / ".settings_baseline.json").exists())
        self.assertEqual(json.loads(self.settings_path.read_text(encoding="utf-8")), initial)
        self.assertEqual(
            json.loads((self.effort_dir / "6101.json").read_text(encoding="utf-8"))["plannerEffort"],
            "medium",
        )
        self.assertEqual(
            json.loads((self.effort_dir / "6102.json").read_text(encoding="utf-8"))["plannerEffort"],
            "low",
        )

    def test_abort_escape_corrupt_and_symlink_safety(self) -> None:
        class DummyBoss:
            def __init__(self) -> None:
                self.window_id_map: dict[int, object] = {}

        # (a) Escape/timeout in Orchestrator picker releases lease cleanly with no per-PID write
        initial = {
            "model": "Orchestrator (Neon)",
            "orchestrator": {"planner": "Gemini Neon (High)", "executor": "Gemini Hydrogen (High)"},
        }
        self.settings_path.write_text(json.dumps(initial), encoding="utf-8")
        no_match = "Switch Model\n  Search: Orchestrator\n  No models match\nKeyboard: esc Clear search\n"
        cleared = "Switch Model\n  Search:\n> Gemini 4 Neon\nKeyboard: esc Go Back\n"
        screens = [self._make_prompt([]), "Switch Model\n  Search:\n", no_match, no_match, cleared, self._make_prompt([])]
        timers: list[object] = []
        times = iter([50.0, 50.06, 50.12, 51.40, 51.46, 51.52])
        boss = DummyBoss()
        win = self._make_window(41, screens, pid=7001)
        boss.window_id_map[win.id] = win

        with (
            patch.dict(sys.modules, self._kitty_stubs(timers)),
            patch.object(app_shortcut, "_matches_foreground_app", return_value=True),
            patch.object(app_shortcut.time, "monotonic", side_effect=lambda: next(times)),
        ):
            app_shortcut._apply_orchestrator_effort(
                boss, win, {"agy"}, "shift+tab", "medium",
                settings_path=self.settings_path, effort_dir=self.effort_dir,
            )
            cb = timers[-1]
            for idx in range(1, len(screens)):
                win.screen_idx = idx
                cb(1)

        self.assertFalse((self.effort_dir / ".settings_baseline.json").exists())
        self.assertFalse((self.effort_dir / "7001.json").exists())
        self.assertEqual(json.loads(self.settings_path.read_text(encoding="utf-8")), initial)

        # (b) Corrupt settings.json fails open without overwriting it
        corrupt_path = self.root / "corrupt_settings.json"
        corrupt_raw = "{not valid json"
        corrupt_path.write_text(corrupt_raw, encoding="utf-8")
        lease = app_shortcut._acquire_settings_effort_lease(
            42, 7002, settings_path=corrupt_path, effort_dir=self.effort_dir
        )
        self.assertIsNone(lease)
        self.assertEqual(corrupt_path.read_text(encoding="utf-8"), corrupt_raw)

        # (c) Symlinked settings.json restores through symlink without replacing it
        real_settings = self.root / "real_settings.json"
        link_settings = self.root / "link_settings.json"
        real_settings.write_text(json.dumps({"model": "Gemini Neon (High)"}), encoding="utf-8")
        link_settings.symlink_to(real_settings)
        lease_sym = app_shortcut._acquire_settings_effort_lease(
            43, 7003, settings_path=link_settings, effort_dir=self.effort_dir
        )
        self.assertIsNotNone(lease_sym)
        real_settings.write_text(json.dumps({"model": "Gemini Neon (Medium)"}), encoding="utf-8")
        app_shortcut._release_settings_effort_lease(
            lease_sym, restore=True, settings_path=link_settings, effort_dir=self.effort_dir
        )
        self.assertTrue(link_settings.is_symlink())
        self.assertEqual(json.loads(real_settings.read_text(encoding="utf-8")), {"model": "Gemini Neon (High)"})

    def test_manual_ctrl_m_model_clears_session_effort_only_when_settings_change(self) -> None:
        class DummyBoss:
            def __init__(self) -> None:
                self.window_id_map: dict[int, object] = {}

        self.settings_path.write_text(json.dumps({"model": "Orchestrator (Neon)"}), encoding="utf-8")
        self.effort_dir.mkdir(parents=True, exist_ok=True)
        this_pid_file = self.effort_dir / "7101.json"
        other_pid_file = self.effort_dir / "7102.json"
        this_pid_file.write_text(json.dumps({"pid": 7101, "startTime": 500, "plannerEffort": "medium"}), encoding="utf-8")
        other_pid_file.write_text(json.dumps({"pid": 7102, "startTime": 600, "plannerEffort": "low"}), encoding="utf-8")

        picker_screen = "Switch Model\n  Search:\n> Orchestrator\n"
        timers: list[object] = []

        with (
            patch.dict(sys.modules, self._kitty_stubs(timers)),
            patch.object(app_shortcut, "_matches_foreground_app", return_value=True),
            patch.object(app_shortcut, "_read_proc_starttime", return_value=500),
            patch.object(app_shortcut, "_nudge_agy_statusline", return_value=True) as nudge_mock,
        ):
            # Case A: Esc cancel (no draft) -> settings unchanged -> keeps 7101.json and 7102.json
            boss = DummyBoss()
            win = self._make_window(51, [self._make_prompt([]), picker_screen, self._make_prompt([])], pid=7101)
            boss.window_id_map[win.id] = win
            app_shortcut._run_stash_cmd(boss, win, {"agy"}, "ctrl+m", "/model")
            cb = timers[-1]
            win.screen_idx = 1
            cb(1)
            win.screen_idx = 2
            cb(1)
            self.assertTrue(this_pid_file.exists())
            self.assertTrue(other_pid_file.exists())
            nudge_mock.assert_not_called()

            # Case B: Confirmed /model change (no draft) -> clears 7101.json only
            timers.clear()
            boss2 = DummyBoss()
            win2 = self._make_window(52, [self._make_prompt([]), picker_screen, self._make_prompt([])], pid=7101)
            boss2.window_id_map[win2.id] = win2
            app_shortcut._run_stash_cmd(boss2, win2, {"agy"}, "ctrl+m", "/model")
            cb2 = timers[-1]
            win2.screen_idx = 1
            cb2(1)
            self.settings_path.write_text(json.dumps({"model": "Gemini 4 Neon"}), encoding="utf-8")
            st = self.settings_path.stat()
            os.utime(self.settings_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
            win2.screen_idx = 2
            cb2(1)
            self.assertFalse(this_pid_file.exists())
            self.assertTrue(other_pid_file.exists())
            nudge_mock.assert_called_once_with(7101)

            # Case C: Confirmed /model change (with draft) -> restores draft and clears 7101.json
            this_pid_file.write_text(json.dumps({"pid": 7101, "startTime": 500, "plannerEffort": "medium"}), encoding="utf-8")
            nudge_mock.reset_mock()
            timers.clear()
            boss3 = DummyBoss()
            draft = "keep my prompt"
            win3 = self._make_window(
                53,
                [self._make_prompt([draft]), self._make_prompt([]), picker_screen, self._make_prompt([])],
                pid=7101,
            )
            boss3.window_id_map[win3.id] = win3
            app_shortcut._run_stash_cmd(boss3, win3, {"agy"}, "ctrl+m", "/model")
            cb3 = timers[-1]
            win3.screen_idx = 1
            cb3(1)
            win3.screen_idx = 2
            cb3(1)
            self.settings_path.write_text(json.dumps({"model": "Orchestrator (Neon)", "orchestrator": {"planner": "Gemini Neon (Low)"}}), encoding="utf-8")
            st2 = self.settings_path.stat()
            os.utime(self.settings_path, ns=(st2.st_atime_ns, st2.st_mtime_ns + 1_000_000))
            win3.screen_idx = 3
            cb3(1)
            self.assertEqual(win3.pasted, [draft])
            self.assertFalse(this_pid_file.exists())
            self.assertTrue(other_pid_file.exists())
            nudge_mock.assert_called_once_with(7101)

    def test_statusline_format_model_per_pid_override_and_start_time_guard(self) -> None:
        self.settings_path.write_text(
            json.dumps(
                {
                    "model": "Orchestrator (Neon)",
                    "orchestrator": {
                        "planner": "Gemini Neon (High)",
                        "executor": "Gemini Hydrogen (High)",
                    },
                }
            ),
            encoding="utf-8",
        )
        self.effort_dir.mkdir(parents=True, exist_ok=True)
        (self.effort_dir / "8201.json").write_text(
            json.dumps(
                {
                    "pid": 8201,
                    "startTime": 444,
                    "planner": "Gemini Neon (Low)",
                    "executor": "Gemini Hydrogen (Medium)",
                    "plannerEffort": "low",
                    "executorEffort": "medium",
                }
            ),
            encoding="utf-8",
        )

        matched = statusline.ANSI_RE.sub(
            "",
            statusline.format_model(
                {"display_name": "Orchestrator (Neon)"},
                settings_path=self.settings_path,
                agy_pid=8201,
                agy_start=444,
                effort_dir=self.effort_dir,
            ),
        )
        self.assertEqual(matched, "Orchestrator (Neon/Hydrogen) (low/medium)")

        reused_pid = statusline.ANSI_RE.sub(
            "",
            statusline.format_model(
                {"display_name": "Orchestrator (Neon)"},
                settings_path=self.settings_path,
                agy_pid=8201,
                agy_start=999,
                effort_dir=self.effort_dir,
            ),
        )
        self.assertEqual(reused_pid, "Orchestrator (Neon/Hydrogen) (high/high)")

        standalone = statusline.ANSI_RE.sub(
            "",
            statusline.format_model(
                {"display_name": "Gemini 4 Neon (Medium)", "effort": "medium"},
                settings_path=self.settings_path,
                agy_pid=8201,
                agy_start=444,
                effort_dir=self.effort_dir,
            ),
        )
        self.assertEqual(standalone, "Gemini 4 Neon (medium)")


class TestAgySendWithModelShortcut(unittest.TestCase):
    def _make_screen(
        self,
        prompt_lines: list[str],
        status: str = "[default]  Gemini Neon (high)",
    ) -> str:
        top = "─" * 40
        body = (
            [f"> {line}" if idx == 0 else f"  {line}" for idx, line in enumerate(prompt_lines)]
            if prompt_lines
            else ["> "]
        )
        return "\n".join([top, *body, top, status])

    def _kitty_stubs(self, timers: dict[int, object], next_id: list[int]) -> dict[str, object]:
        fast_mod = types.ModuleType("kitty.fast_data_types")

        def add_timer(cb: object, interval: float, repeats: bool) -> int:
            tid = next_id[0]
            next_id[0] += 1
            timers[tid] = cb
            return tid

        def remove_timer(tid: int) -> None:
            timers.pop(tid, None)

        fast_mod.add_timer = add_timer
        fast_mod.remove_timer = remove_timer
        kitty_mod = types.ModuleType("kitty")
        kitty_mod.fast_data_types = fast_mod
        return {"kitty": kitty_mod, "kitty.fast_data_types": fast_mod}

    def _make_window_and_boss(self, screen: str) -> tuple[object, object]:
        class DummyWindow:
            def __init__(self, initial: str) -> None:
                self.id = 77
                self.destroyed = False
                self.screen = initial
                self.written: list[str] = []
                self.keys: list[str] = []
                self.pasted: list[str] = []

            def as_text(self, as_ansi: bool = False) -> str:
                return self.screen

            def write_to_child(self, text: str) -> None:
                self.written.append(text)

            def send_key(self, key: str) -> None:
                self.keys.append(key)

            def paste_text(self, text: str) -> None:
                self.pasted.append(text)

        class DummyBoss:
            def __init__(self) -> None:
                self.window_id_map: dict[int, object] = {}

        boss = DummyBoss()
        win = DummyWindow(screen)
        boss.window_id_map[win.id] = win
        return win, boss

    def _tick_all(self, timers: dict[int, object]) -> None:
        for tid, cb in list(timers.items()):
            if tid in timers:
                cb(tid)

    def test_forwards_fallback_when_prompt_hidden(self) -> None:
        win, boss = self._make_window_and_boss("no prompt visible")
        with patch.object(app_shortcut, "_matches_foreground_app", return_value=True):
            app_shortcut._run_agy_send_with_model(
                boss, win, {"agy"}, "alt+c", "Gemini Helium", "medium", "commit all"
            )
        self.assertEqual(win.keys, ["alt+c"])
        self.assertEqual(win.written, [])

    def test_sends_immediately_when_model_and_effort_already_match(self) -> None:
        win, boss = self._make_window_and_boss(
            self._make_screen([], status="[default]  Gemini Helium (medium)")
        )
        timers: dict[int, object] = {}
        with (
            patch.dict(sys.modules, self._kitty_stubs(timers, [1])),
            patch.object(app_shortcut, "_matches_foreground_app", return_value=True),
        ):
            app_shortcut._run_agy_send_with_model(
                boss, win, {"agy"}, "alt+c", "Gemini Helium", "medium", "commit all"
            )
        self.assertEqual(win.written, ["commit all"])
        self.assertEqual(win.keys, ["enter"])
        self.assertEqual(timers, {})

    def test_sets_effort_then_sends_when_only_effort_differs(self) -> None:
        win, boss = self._make_window_and_boss(
            self._make_screen([], status="[default]  Gemini Helium (high)")
        )
        timers: dict[int, object] = {}
        now = [10.0]
        with (
            patch.dict(sys.modules, self._kitty_stubs(timers, [1])),
            patch.object(app_shortcut, "_matches_foreground_app", return_value=True),
            patch.object(app_shortcut, "_acquire_settings_effort_lease", return_value="lease-1"),
            patch.object(app_shortcut, "_schedule_settings_restore"),
            patch.object(app_shortcut, "_foreground_app_pid", return_value=1234),
            patch.object(app_shortcut.time, "monotonic", side_effect=lambda: now[0]),
        ):
            app_shortcut._run_agy_send_with_model(
                boss, win, {"agy"}, "alt+c", "Gemini Helium", "medium", "commit all"
            )
            self.assertEqual(win.written, ["/effort medium"])
            now[0] = 10.6
            self._tick_all(timers)

        self.assertEqual(win.written, ["/effort medium", "commit all"])
        self.assertEqual(win.keys, ["enter", "enter"])

    def test_chains_model_effort_send_and_preserves_draft(self) -> None:
        draft = "wip note"
        win, boss = self._make_window_and_boss(
            self._make_screen([draft], status="[default]  Gemini Neon (high)")
        )
        timers: dict[int, object] = {}
        now = [20.0]
        with (
            patch.dict(sys.modules, self._kitty_stubs(timers, [1])),
            patch.object(app_shortcut, "_matches_foreground_app", return_value=True),
            patch.object(app_shortcut, "_acquire_settings_effort_lease", return_value="lease-2"),
            patch.object(app_shortcut, "_schedule_settings_restore"),
            patch.object(app_shortcut, "_foreground_app_pid", return_value=1234),
            patch.object(app_shortcut.time, "monotonic", side_effect=lambda: now[0]),
        ):
            app_shortcut._run_agy_send_with_model(
                boss, win, {"agy"}, "alt+c", "Gemini Helium", "medium", "commit all"
            )
            # Prompt clears -> sends /model
            win.screen = self._make_screen([], status="[default]  Gemini Neon (high)")
            now[0] = 20.1
            self._tick_all(timers)
            self.assertEqual(win.written, ["/model"])

            # Picker opens -> writes Gemini Helium
            win.screen = "Switch Model\n  Search:\n> Gemini Neon\n"
            now[0] = 20.2
            self._tick_all(timers)
            self.assertEqual(win.written, ["/model", "Gemini Helium"])

            # Filter matches -> presses enter
            win.screen = "Switch Model\n  Search: Gemini Helium\n> Gemini Helium (high)\n"
            now[0] = 20.3
            self._tick_all(timers)
            self.assertEqual(win.keys[-1], "enter")

            # Prompt returns -> chains directly to /effort medium WITHOUT pasting draft yet
            win.screen = self._make_screen([], status="[default]  Gemini Helium (high)")
            now[0] = 20.4
            self._tick_all(timers)
            self.assertEqual(win.written, ["/model", "Gemini Helium", "/effort medium"])
            self.assertEqual(win.pasted, [])

            # Effort grace elapses -> sends commit all WITHOUT pasting draft yet
            now[0] = 21.0
            self._tick_all(timers)
            self.assertEqual(
                win.written, ["/model", "Gemini Helium", "/effort medium", "commit all"]
            )
            self.assertEqual(win.pasted, [])

            # commit all grace elapses -> restores draft once
            now[0] = 21.6
            self._tick_all(timers)
            self.assertEqual(win.pasted, [draft])
            self.assertNotIn(win.id, getattr(boss, "_app_shortcut_stashes", {}))

    def test_aborts_chain_when_model_not_found(self) -> None:
        win, boss = self._make_window_and_boss(
            self._make_screen([], status="[default]  Gemini Neon (high)")
        )
        timers: dict[int, object] = {}
        now = [30.0]
        no_match = (
            "Switch Model\n"
            "  Search: Gemini Helium\n"
            '  No models match "Gemini Helium"\n'
            "Keyboard: esc Clear search\n"
        )
        cleared_picker = "Switch Model\n  Search:\n> Gemini Neon\n"
        with (
            patch.dict(sys.modules, self._kitty_stubs(timers, [1])),
            patch.object(app_shortcut, "_matches_foreground_app", return_value=True),
            patch.object(app_shortcut.time, "monotonic", side_effect=lambda: now[0]),
        ):
            app_shortcut._run_agy_send_with_model(
                boss, win, {"agy"}, "alt+c", "Gemini Helium", "medium", "commit all"
            )
            win.screen = "Switch Model\n  Search:\n> Gemini Neon\n"
            now[0] = 30.1
            self._tick_all(timers)

            win.screen = no_match
            now[0] = 30.2
            self._tick_all(timers)
            now[0] = 31.5
            self._tick_all(timers)

            win.screen = cleared_picker
            now[0] = 31.6
            self._tick_all(timers)

            win.screen = self._make_screen([], status="[default]  Gemini Neon (high)")
            now[0] = 31.7
            self._tick_all(timers)

        self.assertNotIn("/effort medium", win.written)
        self.assertNotIn("commit all", win.written)

    def test_handle_result_parses_pipe_payload(self) -> None:
        win, boss = self._make_window_and_boss(
            self._make_screen([], status="[default]  Gemini Helium (medium)")
        )
        with (
            patch.object(app_shortcut, "_matches_foreground_app", return_value=True),
            patch.object(app_shortcut, "_run_agy_send_with_model") as mock_run,
        ):
            app_shortcut.handle_result(
                [
                    "app_shortcut.py",
                    "agy",
                    "alt+c",
                    "agy-send-with-model",
                    "Gemini",
                    "Helium|medium|commit",
                    "all",
                ],
                "",
                win.id,
                boss,
            )
        mock_run.assert_called_once_with(
            boss, win, {"agy"}, "alt+c", "Gemini Helium", "medium", "commit all"
        )


class TestPrependCmdShortcut(unittest.TestCase):
    _make_screen = TestAgySendWithModelShortcut._make_screen
    _make_window_and_boss = TestAgySendWithModelShortcut._make_window_and_boss
    _kitty_stubs = TestAgySendWithModelShortcut._kitty_stubs
    _tick_all = TestAgySendWithModelShortcut._tick_all

    def test_empty_prompt_sends_cmd_directly(self) -> None:
        win, boss = self._make_window_and_boss(self._make_screen([]))
        timers: dict[int, object] = {}
        with patch.dict(sys.modules, self._kitty_stubs(timers, [1])):
            app_shortcut._run_prepend_cmd(boss, win, {"agy"}, "alt+s", "/compact")
        self.assertEqual(win.written, ["/compact"])
        self.assertEqual(win.keys, ["enter"])
        self.assertEqual(timers, {})

    def test_overlay_forwards_fallback_key(self) -> None:
        win, boss = self._make_window_and_boss("Switch Model\n> Gemini Neon\n")
        timers: dict[int, object] = {}
        with patch.dict(sys.modules, self._kitty_stubs(timers, [1])):
            app_shortcut._run_prepend_cmd(boss, win, {"agy"}, "alt+s", "/compact")
        self.assertEqual(win.written, [])
        self.assertEqual(win.keys, ["alt+s"])

    def test_prepends_cmd_to_single_line_draft(self) -> None:
        draft = "keep the auth refactoring details"
        win, boss = self._make_window_and_boss(self._make_screen([draft]))
        timers: dict[int, object] = {}
        now = [10.0]
        with (
            patch.dict(sys.modules, self._kitty_stubs(timers, [1])),
            patch.object(app_shortcut, "_matches_foreground_app", return_value=True),
            patch.object(app_shortcut.time, "monotonic", side_effect=lambda: now[0]),
        ):
            app_shortcut._run_prepend_cmd(boss, win, {"agy"}, "alt+s", "/compact")
            self.assertEqual(win.pasted, [])
            win.screen = self._make_screen([])
            now[0] = 10.1
            self._tick_all(timers)

        self.assertEqual(win.pasted, [f"/compact {draft}"])
        self.assertEqual(win.keys[-1], "enter")
        self.assertEqual(timers, {})

    def test_prepends_cmd_to_multiline_draft(self) -> None:
        lines = ["keep auth changes", "and db migration notes"]
        draft = "\n".join(lines)
        win, boss = self._make_window_and_boss(self._make_screen(lines))
        timers: dict[int, object] = {}
        now = [10.0]
        with (
            patch.dict(sys.modules, self._kitty_stubs(timers, [1])),
            patch.object(app_shortcut, "_matches_foreground_app", return_value=True),
            patch.object(app_shortcut.time, "monotonic", side_effect=lambda: now[0]),
        ):
            app_shortcut._run_prepend_cmd(boss, win, {"agy"}, "alt+s", "/compact")
            win.screen = self._make_screen([])
            now[0] = 10.1
            self._tick_all(timers)

        self.assertEqual(win.pasted, [f"/compact {draft}"])
        self.assertEqual(win.keys[-1], "enter")
        self.assertEqual(timers, {})

    def test_does_not_double_prefix_existing_cmd(self) -> None:
        win, boss = self._make_window_and_boss(
            self._make_screen(["/compact keep auth changes"])
        )
        timers: dict[int, object] = {}
        with patch.dict(sys.modules, self._kitty_stubs(timers, [1])):
            app_shortcut._run_prepend_cmd(boss, win, {"agy"}, "alt+s", "/compact")
        self.assertEqual(win.written, [])
        self.assertEqual(win.pasted, [])
        self.assertEqual(win.keys, ["enter"])
        self.assertEqual(timers, {})

    def test_handle_result_dispatches_prepend_cmd(self) -> None:
        win, boss = self._make_window_and_boss(self._make_screen([]))
        with (
            patch.object(app_shortcut, "_matches_foreground_app", return_value=True),
            patch.object(app_shortcut, "_run_prepend_cmd") as mock_run,
        ):
            app_shortcut.handle_result(
                ["app_shortcut.py", "agy", "alt+s", "prepend-cmd", "/compact"],
                "",
                win.id,
                boss,
            )
        mock_run.assert_called_once_with(boss, win, {"agy"}, "alt+s", "/compact")


if __name__ == "__main__":
    unittest.main()
