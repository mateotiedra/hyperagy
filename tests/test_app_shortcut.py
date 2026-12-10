from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import types
import unittest


def _load_app_shortcut():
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

    mod_path = Path(__file__).resolve().parent.parent / "kitty" / "app_shortcut.py"
    spec = importlib.util.spec_from_file_location("app_shortcut", mod_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


app_shortcut = _load_app_shortcut()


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

    def test_effort_cycling_4_tiers(self) -> None:
        self.assertEqual(app_shortcut._next_effort("Gemini 4 Neon", "low"), "medium")
        self.assertEqual(app_shortcut._next_effort("Gemini 4 Neon", "medium"), "high")
        self.assertEqual(app_shortcut._next_effort("Gemini 4 Neon", "high"), "xhigh")
        self.assertEqual(app_shortcut._next_effort("Gemini 4 Neon", "xhigh"), "low")

    def test_effort_cycling_3_tiers(self) -> None:
        self.assertEqual(app_shortcut._next_effort("Gemini 4 Carbon", "high"), "low")
        self.assertEqual(app_shortcut._next_effort("Claude Opus 5.5", "low"), "medium")
        self.assertEqual(app_shortcut._next_effort("Claude Opus 5.5", "high"), "low")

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
        models = ["Gemini 4 Neon", "Gemini 4 Carbon", "Gemini 4 Hydrogen", "Orchestrator"]
        self.assertEqual(app_shortcut._next_model("Gemini 4 Neon", models), "Gemini 4 Carbon")
        self.assertEqual(app_shortcut._next_model("Gemini 4 Carbon", models), "Gemini 4 Hydrogen")
        self.assertEqual(app_shortcut._next_model("Gemini 4 Hydrogen", models), "Orchestrator")
        self.assertEqual(app_shortcut._next_model("Orchestrator", models), "Gemini 4 Neon")
        self.assertEqual(app_shortcut._next_model("Orchestrator (Neon)", models), "Gemini 4 Neon")
        self.assertEqual(app_shortcut._next_model("Claude Opus 5.5", models), "Gemini 4 Neon")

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


if __name__ == "__main__":
    unittest.main()
