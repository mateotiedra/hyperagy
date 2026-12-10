from __future__ import annotations

import contextlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


def _load_module(name: str, rel_path: str):
    mod_path = Path(__file__).resolve().parent.parent / rel_path
    spec = importlib.util.spec_from_file_location(name, mod_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


hook_mod = _load_module("session_bridge_hook", "agy/session-bridge-hook.py")
switcher_mod = _load_module("session_bridge_switcher", "kitty/session-bridge-switcher.py")


class TestSessionBridgeHookAndConfig(unittest.TestCase):
    def test_emit_ok_allows_pre_tool_use_and_empty_for_others(self) -> None:
        for event, expected in (
            ("PreToolUse", '{"decision": "allow"}\n'),
            ("PostToolUse", "{}\n"),
            ("Stop", "{}\n"),
            ("", "{}\n"),
        ):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                hook_mod.emit_ok(event)
            self.assertEqual(buf.getvalue(), expected)

    def test_hooks_json_schema_and_portable_paths(self) -> None:
        hooks_path = Path(__file__).resolve().parent.parent / "agy" / "hooks.json"
        raw = hooks_path.read_text(encoding="utf-8")
        self.assertNotIn("/home/", raw)

        data = json.loads(raw)
        bridge = data["session-bridge"]
        self.assertIn("PreToolUse", bridge)
        self.assertIn("PostToolUse", bridge)
        self.assertIn("Stop", bridge)
        self.assertEqual(bridge["PreToolUse"][0]["matcher"], "ask_question")
        self.assertEqual(bridge["PostToolUse"][0]["matcher"], "ask_question")
        self.assertEqual(
            bridge["PreToolUse"][0]["hooks"][0]["command"],
            "~/.gemini/antigravity-cli/session-bridge-hook.py",
        )


class TestSessionBridgeSwitcher(unittest.TestCase):
    def test_format_elapsed(self) -> None:
        self.assertEqual(switcher_mod.format_elapsed(None), "")
        self.assertEqual(switcher_mod.format_elapsed("not-a-date"), "")
        self.assertEqual(switcher_mod.format_elapsed("2099-01-01T00:00:00Z"), "just now")

        with patch.object(switcher_mod, "datetime") as mock_dt:
            from datetime import datetime, timezone

            mock_dt.now.return_value = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
            mock_dt.fromisoformat.side_effect = datetime.fromisoformat
            self.assertEqual(switcher_mod.format_elapsed("2026-12-10T11:59:30Z"), "30s ago")
            self.assertEqual(switcher_mod.format_elapsed("2026-12-10T11:45:00Z"), "15m ago")
            self.assertEqual(switcher_mod.format_elapsed("2026-12-10T09:30:00Z"), "2h 30m ago")

    def test_load_sessions_excludes_self_and_sorts_by_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            records = [
                {
                    "pid": 1001,
                    "sessionName": "✦ self-pane",
                    "kittyWindowId": 10,
                    "kittySocketPath": "unix:/tmp/kitty-1",
                    "kittyPid": 999,
                    "state": "waiting",
                    "cwd": "/tmp/self",
                    "updatedAt": "2026-12-10T12:00:00Z",
                },
                {
                    "pid": 1002,
                    "sessionName": "idle-proj",
                    "kittyWindowId": 11,
                    "kittySocketPath": "unix:/tmp/kitty-1",
                    "kittyPid": 999,
                    "state": "idle",
                    "cwd": "/tmp/idle",
                    "updatedAt": "2026-12-10T12:00:00Z",
                },
                {
                    "pid": 1003,
                    "sessionName": "working-proj",
                    "kittyWindowId": 12,
                    "kittySocketPath": "unix:/tmp/kitty-1",
                    "kittyPid": 999,
                    "state": "working",
                    "cwd": "/tmp/work",
                    "updatedAt": "2026-12-10T12:00:00Z",
                },
                {
                    "pid": 1004,
                    "sessionName": "waiting-proj",
                    "kittyWindowId": 13,
                    "kittySocketPath": "unix:/tmp/kitty-1",
                    "kittyPid": 999,
                    "state": "waiting",
                    "waitingSince": "2026-12-10T11:58:00Z",
                    "cwd": "/tmp/wait",
                    "updatedAt": "2026-12-10T11:58:00Z",
                },
            ]
            for rec in records:
                (tmp_dir / f"{rec['pid']}.json").write_text(json.dumps(rec), encoding="utf-8")

            with (
                patch.object(switcher_mod, "SESSIONS_DIR", tmp_dir),
                patch.object(switcher_mod, "is_pid_alive", return_value=True),
                patch.object(switcher_mod, "read_start_time", return_value=None),
            ):
                entries = switcher_mod.load_sessions(
                    active_win_id=10,
                    active_kitty_pid=999,
                    active_sock="unix:/tmp/kitty-1",
                )

            self.assertEqual(
                [e["sessionName"] for e in entries],
                ["waiting-proj", "working-proj", "idle-proj"],
            )


if __name__ == "__main__":
    unittest.main()
