from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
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
statusline_mod = _load_module("session_bridge_statusline", "agy/statusline.py")
switcher_mod = _load_module("session_bridge_switcher", "kitty/session-bridge-switcher.py")
watcher_mod = _load_module("session_bridge_watcher", "kitty/session_bridge_watcher.py")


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

    def test_load_sessions_prunes_zombie_and_acknowledges_completion_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            zombie_pid = 2001
            (tmp_dir / f"{zombie_pid}.json").write_text(
                json.dumps(
                    {
                        "pid": zombie_pid,
                        "kittyWindowId": 2,
                        "kittySocketPath": "unix:/tmp/kitty-1",
                        "kittyPid": 999,
                        "state": "waiting",
                    }
                ),
                encoding="utf-8",
            )
            (tmp_dir / f".{zombie_pid}.lock").write_text("", encoding="utf-8")

            comp_pid = 2002
            (tmp_dir / f"{comp_pid}.json").write_text(
                json.dumps(
                    {
                        "pid": comp_pid,
                        "sessionName": "✦ done",
                        "kittyWindowId": 3,
                        "kittySocketPath": "unix:/tmp/kitty-1",
                        "kittyPid": 999,
                        "state": "waiting",
                        "waitingSince": "2026-12-10T12:00:00Z",
                        "agyWaitReason": "completion",
                    }
                ),
                encoding="utf-8",
            )
            ask_pid = 2003
            (tmp_dir / f"{ask_pid}.json").write_text(
                json.dumps(
                    {
                        "pid": ask_pid,
                        "sessionName": "✦ ask",
                        "kittyWindowId": 4,
                        "kittySocketPath": "unix:/tmp/kitty-1",
                        "kittyPid": 999,
                        "state": "waiting",
                        "waitingSince": "2026-12-10T12:00:00Z",
                        "agyWaitReason": "ask_question",
                    }
                ),
                encoding="utf-8",
            )
            omp_pid = 2004
            (tmp_dir / f"{omp_pid}.json").write_text(
                json.dumps(
                    {
                        "pid": omp_pid,
                        "sessionName": "omp-session",
                        "kittyWindowId": 5,
                        "kittySocketPath": "unix:/tmp/kitty-1",
                        "kittyPid": 999,
                        "state": "waiting",
                        "waitingSince": "2026-12-10T12:00:00Z",
                    }
                ),
                encoding="utf-8",
            )

            def fake_proc_info(pid: int):
                if pid == zombie_pid:
                    return ("agy", "Z", 1, 100)
                return ("agy", "S", 1, 200)

            with (
                patch.object(switcher_mod, "SESSIONS_DIR", tmp_dir),
                patch.object(switcher_mod.os, "kill", return_value=None),
                patch.object(switcher_mod, "read_proc_info", side_effect=fake_proc_info),
            ):
                entries = switcher_mod.load_sessions(active_win_id=10, active_kitty_pid=999)

            self.assertFalse((tmp_dir / f"{zombie_pid}.json").exists())
            self.assertFalse((tmp_dir / f".{zombie_pid}.lock").exists())
            self.assertEqual(len(entries), 3)

            self.assertTrue(switcher_mod.acknowledge_agy_completion({"pid": comp_pid}, sessions_dir=tmp_dir))
            comp_after = json.loads((tmp_dir / f"{comp_pid}.json").read_text(encoding="utf-8"))
            self.assertEqual(comp_after["state"], "idle")
            self.assertNotIn("waitingSince", comp_after)
            self.assertNotIn("agyWaitReason", comp_after)

            self.assertFalse(switcher_mod.acknowledge_agy_completion({"pid": ask_pid}, sessions_dir=tmp_dir))
            self.assertFalse(switcher_mod.acknowledge_agy_completion({"pid": omp_pid}, sessions_dir=tmp_dir))
            self.assertEqual(
                json.loads((tmp_dir / f"{ask_pid}.json").read_text(encoding="utf-8"))["state"],
                "waiting",
            )
            self.assertEqual(
                json.loads((tmp_dir / f"{omp_pid}.json").read_text(encoding="utf-8"))["state"],
                "waiting",
            )


class TestStatuslineSessionBridge(unittest.TestCase):
    def _env(self, win_id: int = 4, sock: str = "unix:/tmp/kitty-10", kpid: int = 10) -> dict[str, str]:
        return {
            "KITTY_WINDOW_ID": str(win_id),
            "KITTY_LISTEN_ON": sock,
            "KITTY_PID": str(kpid),
        }

    def test_unknown_kitty_focus_does_not_mark_waiting(self) -> None:
        for focused in (None, False):
            with tempfile.TemporaryDirectory() as tmp:
                tmp_dir = Path(tmp)
                agy_pid = 4242
                (tmp_dir / f"{agy_pid}.json").write_text(
                    json.dumps(
                        {
                            "pid": agy_pid,
                            "kittyWindowId": 4,
                            "kittySocketPath": "unix:/tmp/kitty-10",
                            "kittyPid": 10,
                            "state": "working",
                            "startTime": 12345,
                        }
                    ),
                    encoding="utf-8",
                )

                with (
                    patch.dict(os.environ, self._env(), clear=False),
                    patch.object(statusline_mod, "SESSIONS_DIR", tmp_dir),
                    patch.object(statusline_mod, "find_agy_process", return_value=(agy_pid, 12345)),
                    patch.object(statusline_mod, "query_kitty_focused", return_value=focused),
                    patch.object(statusline_mod, "is_pid_alive", return_value=True),
                    patch.object(statusline_mod, "read_proc_info", return_value=("agy", "S", 1, 12345)),
                ):
                    counts = statusline_mod.sync_session_bridge({"agent_state": "idle", "cwd": "/tmp"})

                self.assertEqual(counts, (0, 0, 1))
                saved = json.loads((tmp_dir / f"{agy_pid}.json").read_text(encoding="utf-8"))
                self.assertEqual(saved["state"], "idle")
                self.assertNotIn("waitingSince", saved)
                self.assertNotIn("agyWaitReason", saved)

    def test_statusline_preserves_hook_completion_waiting_until_focused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            agy_pid = 4251
            (tmp_dir / f"{agy_pid}.json").write_text(
                json.dumps(
                    {
                        "pid": agy_pid,
                        "kittyWindowId": 4,
                        "kittySocketPath": "unix:/tmp/kitty-10",
                        "kittyPid": 10,
                        "state": "waiting",
                        "waitingSince": "2026-12-10T12:00:00Z",
                        "agyWaitReason": "completion",
                        "startTime": 12345,
                    }
                ),
                encoding="utf-8",
            )

            counts, saved = self._sync_with_payload(
                tmp_dir,
                agy_pid,
                {"agent_state": "idle", "cwd": "/tmp"},
                focused=False,
            )
            self.assertEqual(counts, (1, 0, 1))
            self.assertEqual(saved["state"], "waiting")
            self.assertEqual(saved["agyWaitReason"], "completion")

            counts, saved = self._sync_with_payload(
                tmp_dir,
                agy_pid,
                {"agent_state": "idle", "cwd": "/tmp"},
                focused=True,
            )
            self.assertEqual(counts, (0, 0, 1))
            self.assertEqual(saved["state"], "idle")
            self.assertNotIn("waitingSince", saved)
            self.assertNotIn("agyWaitReason", saved)

    def test_cancelled_ask_question_clears_when_focused_and_downgrades_when_unfocused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            agy_pid = 4243
            state_path = tmp_dir / f"{agy_pid}.json"
            base = {
                "pid": agy_pid,
                "kittyWindowId": 4,
                "kittySocketPath": "unix:/tmp/kitty-10",
                "kittyPid": 10,
                "state": "waiting",
                "waitingSince": "2026-12-10T12:00:00Z",
                "agyWaitReason": "ask_question",
                "startTime": 12345,
            }

            # Unfocused idle after ask_question -> remains waiting, downgraded to completion
            state_path.write_text(json.dumps(base), encoding="utf-8")
            with (
                patch.dict(os.environ, self._env(), clear=False),
                patch.object(statusline_mod, "SESSIONS_DIR", tmp_dir),
                patch.object(statusline_mod, "find_agy_process", return_value=(agy_pid, 12345)),
                patch.object(statusline_mod, "query_kitty_focused", return_value=False),
                patch.object(statusline_mod, "is_pid_alive", return_value=True),
                patch.object(statusline_mod, "read_proc_info", return_value=("agy", "S", 1, 12345)),
            ):
                counts = statusline_mod.sync_session_bridge({"agent_state": "idle", "cwd": "/tmp"})
            self.assertEqual(counts, (1, 0, 1))
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["state"], "waiting")
            self.assertEqual(saved["agyWaitReason"], "completion")

            # Focused idle after ask_question -> cleared to idle
            state_path.write_text(json.dumps(base), encoding="utf-8")
            with (
                patch.dict(os.environ, self._env(), clear=False),
                patch.object(statusline_mod, "SESSIONS_DIR", tmp_dir),
                patch.object(statusline_mod, "find_agy_process", return_value=(agy_pid, 12345)),
                patch.object(statusline_mod, "query_kitty_focused", return_value=True),
                patch.object(statusline_mod, "is_pid_alive", return_value=True),
                patch.object(statusline_mod, "read_proc_info", return_value=("agy", "S", 1, 12345)),
            ):
                counts = statusline_mod.sync_session_bridge({"agent_state": "idle", "cwd": "/tmp"})
            self.assertEqual(counts, (0, 0, 1))
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["state"], "idle")

    def test_zombie_pruned_and_reparented_fallback_and_temp_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            live_pid = 4244
            zombie_pid = 4245
            (tmp_dir / f"{live_pid}.json").write_text(
                json.dumps(
                    {
                        "pid": live_pid,
                        "kittyWindowId": 4,
                        "kittySocketPath": "unix:/tmp/kitty-10",
                        "kittyPid": 10,
                        "state": "waiting",
                        "agyWaitReason": "completion",
                        "updatedAt": "2026-12-10T12:00:00Z",
                        "startTime": 555,
                    }
                ),
                encoding="utf-8",
            )
            (tmp_dir / f"{zombie_pid}.json").write_text(
                json.dumps(
                    {
                        "pid": zombie_pid,
                        "kittyWindowId": 9,
                        "kittySocketPath": "unix:/tmp/kitty-10",
                        "kittyPid": 10,
                        "state": "waiting",
                        "startTime": 666,
                    }
                ),
                encoding="utf-8",
            )
            (tmp_dir / f".{zombie_pid}.lock").write_text("", encoding="utf-8")

            def fake_proc_info(pid: int):
                if pid == zombie_pid:
                    return ("agy", "Z", 1, 666)
                if pid == live_pid:
                    return ("agy", "S", 1, 555)
                return None

            with (
                patch.dict(os.environ, self._env(), clear=False),
                patch.object(statusline_mod, "SESSIONS_DIR", tmp_dir),
                patch.object(statusline_mod, "find_agy_process", return_value=None),
                patch.object(statusline_mod, "query_kitty_focused", return_value=True),
                patch.object(statusline_mod.os, "kill", return_value=None),
                patch.object(statusline_mod, "read_proc_info", side_effect=fake_proc_info),
            ):
                counts = statusline_mod.sync_session_bridge({"agent_state": "idle", "cwd": "/tmp"})

            self.assertEqual(counts, (0, 0, 1))
            self.assertFalse((tmp_dir / f"{zombie_pid}.json").exists())
            self.assertFalse((tmp_dir / f".{zombie_pid}.lock").exists())
            self.assertEqual(
                json.loads((tmp_dir / f"{live_pid}.json").read_text(encoding="utf-8"))["state"],
                "idle",
            )

            # write_json_atomic cleans up unique temp file if os.replace fails
            target = tmp_dir / "4244.json"
            with (
                patch.object(statusline_mod, "SESSIONS_DIR", tmp_dir),
                patch.object(statusline_mod.os, "replace", side_effect=OSError("disk full")),
            ):
                with self.assertRaises(OSError):
                    statusline_mod.write_json_atomic(target, {"pid": 4244, "state": "idle"})
            self.assertEqual(list(tmp_dir.glob("*.tmp")), [])

    def _sync_with_payload(
        self,
        tmp_dir: Path,
        agy_pid: int,
        payload: dict[str, object],
        focused: bool | None = False,
    ) -> tuple[tuple[int, int, int] | None, dict[str, object]]:
        with (
            patch.dict(os.environ, self._env(), clear=False),
            patch.object(statusline_mod, "SESSIONS_DIR", tmp_dir),
            patch.object(statusline_mod, "find_agy_process", return_value=(agy_pid, 12345)),
            patch.object(statusline_mod, "query_kitty_focused", return_value=focused),
            patch.object(statusline_mod, "is_pid_alive", return_value=True),
            patch.object(statusline_mod, "read_proc_info", return_value=("agy", "S", 1, 12345)),
        ):
            counts = statusline_mod.sync_session_bridge(dict(payload))
        saved = json.loads((tmp_dir / f"{agy_pid}.json").read_text(encoding="utf-8"))
        return counts, saved

    def test_idle_with_active_background_work_stays_working_until_done(self) -> None:
        base_record = {
            "pid": 4246,
            "kittyWindowId": 4,
            "kittySocketPath": "unix:/tmp/kitty-10",
            "kittyPid": 10,
            "state": "working",
            "startTime": 12345,
        }
        active_payloads = (
            {"agent_state": "idle", "cwd": "/tmp", "task_count": 1},
            {"agent_state": "idle", "cwd": "/tmp", "pending_input_count": 1},
            {"agent_state": "idle", "cwd": "/tmp", "subagents": [{"name": "research", "status": "running"}]},
            {"agent_state": "idle", "cwd": "/tmp", "subagents": [{"name": "research", "status": "waiting"}]},
        )
        for payload in active_payloads:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_dir = Path(tmp)
                (tmp_dir / "4246.json").write_text(json.dumps(base_record), encoding="utf-8")
                counts, saved = self._sync_with_payload(tmp_dir, 4246, payload, focused=False)
                self.assertEqual(counts, (0, 1, 1))
                self.assertEqual(saved["state"], "working")
                self.assertNotIn("waitingSince", saved)
                self.assertNotIn("agyWaitReason", saved)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            (tmp_dir / "4246.json").write_text(json.dumps(base_record), encoding="utf-8")
            counts, saved = self._sync_with_payload(
                tmp_dir,
                4246,
                {
                    "agent_state": "idle",
                    "cwd": "/tmp",
                    "task_count": 0,
                    "pending_input_count": 0,
                    "subagents": [{"name": "research", "status": "completed"}],
                },
                focused=False,
            )
            self.assertEqual(counts, (0, 0, 1))
            self.assertEqual(saved["state"], "idle")
            self.assertNotIn("waitingSince", saved)
            self.assertNotIn("agyWaitReason", saved)

    def test_tool_confirmation_sets_waiting_even_with_background_work(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            agy_pid = 4247
            (tmp_dir / f"{agy_pid}.json").write_text(
                json.dumps(
                    {
                        "pid": agy_pid,
                        "kittyWindowId": 4,
                        "kittySocketPath": "unix:/tmp/kitty-10",
                        "kittyPid": 10,
                        "state": "working",
                        "startTime": 12345,
                    }
                ),
                encoding="utf-8",
            )
            counts, saved = self._sync_with_payload(
                tmp_dir,
                agy_pid,
                {
                    "agent_state": "tool_use",
                    "tool_confirmation_pending": True,
                    "task_count": 1,
                    "subagents": [{"name": "research", "status": "running"}],
                    "cwd": "/tmp",
                },
                focused=True,
            )
            self.assertEqual(counts, (1, 0, 1))
            self.assertEqual(saved["state"], "waiting")
            self.assertEqual(saved["agyWaitReason"], "input")

    def test_daemon_task_count_does_not_overwrite_waiting_or_idle(self) -> None:
        for initial_state, expected_counts, expected_reason in (
            ("waiting", (1, 0, 1), "completion"),
            ("idle", (0, 0, 1), None),
        ):
            with tempfile.TemporaryDirectory() as tmp:
                tmp_dir = Path(tmp)
                agy_pid = 4248
                record = {
                    "pid": agy_pid,
                    "kittyWindowId": 4,
                    "kittySocketPath": "unix:/tmp/kitty-10",
                    "kittyPid": 10,
                    "state": initial_state,
                    "startTime": 12345,
                }
                if initial_state == "waiting":
                    record["waitingSince"] = "2026-12-10T12:00:00Z"
                    record["agyWaitReason"] = "completion"
                (tmp_dir / f"{agy_pid}.json").write_text(json.dumps(record), encoding="utf-8")

                counts, saved = self._sync_with_payload(
                    tmp_dir,
                    agy_pid,
                    {"agent_state": "idle", "task_count": 1, "cwd": "/tmp"},
                    focused=False,
                )
                self.assertEqual(counts, expected_counts)
                self.assertEqual(saved["state"], initial_state)
                self.assertEqual(saved.get("agyWaitReason"), expected_reason)

    def test_cancelled_transitions_to_idle_when_unfocused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            agy_pid = 4249
            (tmp_dir / f"{agy_pid}.json").write_text(
                json.dumps(
                    {
                        "pid": agy_pid,
                        "kittyWindowId": 4,
                        "kittySocketPath": "unix:/tmp/kitty-10",
                        "kittyPid": 10,
                        "state": "working",
                        "startTime": 12345,
                    }
                ),
                encoding="utf-8",
            )
            counts, saved = self._sync_with_payload(
                tmp_dir,
                agy_pid,
                {"agent_state": "cancelled", "cwd": "/tmp"},
                focused=False,
            )
            self.assertEqual(counts, (0, 0, 1))
            self.assertEqual(saved["state"], "idle")
            self.assertNotIn("waitingSince", saved)
            self.assertNotIn("agyWaitReason", saved)

    def test_conversation_id_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            agy_pid = 4250
            full_conv_id = "12345678-abcd-ef01-2345-6789abcdef01"

            _, saved = self._sync_with_payload(
                tmp_dir,
                agy_pid,
                {"agent_state": "idle", "conversation_id": full_conv_id, "cwd": "/tmp"},
                focused=True,
            )
            self.assertEqual(saved["agyConversationId"], full_conv_id)
            self.assertEqual(saved["sessionId"], "12345678")

            # Preserved when omitted
            _, saved = self._sync_with_payload(
                tmp_dir,
                agy_pid,
                {"agent_state": "working", "cwd": "/tmp"},
                focused=True,
            )
            self.assertEqual(saved["agyConversationId"], full_conv_id)
            self.assertEqual(saved["sessionId"], "12345678")

            # Cleared when explicitly empty
            _, saved = self._sync_with_payload(
                tmp_dir,
                agy_pid,
                {"agent_state": "idle", "conversation_id": "", "cwd": "/tmp"},
                focused=True,
            )
            self.assertNotIn("agyConversationId", saved)
            self.assertEqual(saved["sessionId"], f"agy-{agy_pid}")


class TestHookStopAndZombie(unittest.TestCase):
    def test_stop_hook_focus_states(self) -> None:
        env = {
            "KITTY_WINDOW_ID": "4",
            "KITTY_LISTEN_ON": "unix:/tmp/kitty-10",
            "KITTY_PID": "10",
        }
        for focused, expected_state, expected_reason in (
            (None, "idle", None),
            (True, "idle", None),
            (False, "waiting", "completion"),
        ):
            with tempfile.TemporaryDirectory() as tmp:
                tmp_dir = Path(tmp)
                agy_pid = 5150
                stdin_payload = json.dumps({"hookEventName": "Stop", "cwd": "/tmp"})
                buf = io.StringIO()
                with (
                    patch.dict(os.environ, env, clear=False),
                    patch.object(hook_mod, "SESSIONS_DIR", tmp_dir),
                    patch.object(hook_mod, "find_agy_process", return_value=(agy_pid, 777)),
                    patch.object(hook_mod, "query_kitty_focused", return_value=focused),
                    patch.object(hook_mod, "read_proc_info", return_value=("agy", "S", 1, 777)),
                    patch.object(hook_mod.sys, "stdin", io.StringIO(stdin_payload)),
                    contextlib.redirect_stdout(buf),
                ):
                    hook_mod.main()

                self.assertEqual(buf.getvalue(), "{}\n")
                saved = json.loads((tmp_dir / f"{agy_pid}.json").read_text(encoding="utf-8"))
                self.assertEqual(saved["state"], expected_state)
                self.assertEqual(saved.get("agyWaitReason"), expected_reason)

    def _run_hook(
        self,
        tmp_dir: Path,
        agy_pid: int,
        payload: dict[str, object],
        focused: bool | None = False,
    ) -> tuple[str, dict[str, object]]:
        env = {
            "KITTY_WINDOW_ID": "4",
            "KITTY_LISTEN_ON": "unix:/tmp/kitty-10",
            "KITTY_PID": "10",
        }
        stdin_payload = json.dumps(payload)
        buf = io.StringIO()
        with (
            patch.dict(os.environ, env, clear=False),
            patch.object(hook_mod, "SESSIONS_DIR", tmp_dir),
            patch.object(hook_mod, "find_agy_process", return_value=(agy_pid, 777)),
            patch.object(hook_mod, "query_kitty_focused", return_value=focused),
            patch.object(hook_mod, "read_proc_info", return_value=("agy", "S", 1, 777)),
            patch.object(hook_mod.sys, "stdin", io.StringIO(stdin_payload)),
            contextlib.redirect_stdout(buf),
        ):
            hook_mod.main()
        saved = json.loads((tmp_dir / f"{agy_pid}.json").read_text(encoding="utf-8"))
        return buf.getvalue(), saved

    def test_stop_hook_non_final_and_canceled_transitions(self) -> None:
        cases = (
            ({"hookEventName": "Stop", "fullyIdle": False, "cwd": "/tmp"}, "working"),
            (
                {
                    "hookEventName": "Stop",
                    "fullyIdle": True,
                    "terminationReason": "TERMINAL_STEP_TYPE",
                    "cwd": "/tmp",
                },
                "working",
            ),
            (
                {
                    "hookEventName": "Stop",
                    "fullyIdle": True,
                    "terminationReason": "USER_CANCELED",
                    "cwd": "/tmp",
                },
                "idle",
            ),
        )
        for payload, expected_state in cases:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_dir = Path(tmp)
                agy_pid = 5152
                (tmp_dir / f"{agy_pid}.json").write_text(
                    json.dumps(
                        {
                            "pid": agy_pid,
                            "kittyWindowId": 4,
                            "kittySocketPath": "unix:/tmp/kitty-10",
                            "kittyPid": 10,
                            "state": "waiting",
                            "waitingSince": "2026-12-10T12:00:00Z",
                            "agyWaitReason": "completion",
                            "startTime": 777,
                        }
                    ),
                    encoding="utf-8",
                )
                out, saved = self._run_hook(tmp_dir, agy_pid, payload, focused=False)
                self.assertEqual(out, "{}\n")
                self.assertEqual(saved["state"], expected_state)
                self.assertNotIn("waitingSince", saved)
                self.assertNotIn("agyWaitReason", saved)

    def test_foreign_conversation_hooks_do_not_mutate_root_state(self) -> None:
        root_conv = "root-1111-2222-3333-444444444444"
        sub_conv = "subagent-9999-8888-7777-666666666666"
        for initial_record in (
            {
                "pid": 5153,
                "sessionName": "✦ root",
                "kittyWindowId": 4,
                "kittySocketPath": "unix:/tmp/kitty-10",
                "kittyPid": 10,
                "state": "working",
                "sessionId": root_conv[:8],
                "agyConversationId": root_conv,
                "startTime": 777,
            },
            {
                "pid": 5153,
                "sessionName": "✦ root",
                "kittyWindowId": 4,
                "kittySocketPath": "unix:/tmp/kitty-10",
                "kittyPid": 10,
                "state": "working",
                "sessionId": root_conv[:8],
                "startTime": 777,
            },
        ):
            for event_name, expected_out in (
                ("Stop", "{}\n"),
                ("PreToolUse", '{"decision": "allow"}\n'),
            ):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_dir = Path(tmp)
                    state_path = tmp_dir / "5153.json"
                    raw_initial = json.dumps(initial_record)
                    state_path.write_text(raw_initial, encoding="utf-8")

                    out, saved = self._run_hook(
                        tmp_dir,
                        5153,
                        {
                            "hookEventName": event_name,
                            "conversationId": sub_conv,
                            "fullyIdle": True,
                            "cwd": "/tmp",
                        },
                        focused=False,
                    )
                    self.assertEqual(out, expected_out)
                    self.assertEqual(saved, initial_record)
                    self.assertEqual(state_path.read_text(encoding="utf-8"), raw_initial)

    def test_find_existing_bridge_ignores_zombies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            zombie_pid = 5151
            (tmp_dir / f"{zombie_pid}.json").write_text(
                json.dumps(
                    {
                        "pid": zombie_pid,
                        "kittyWindowId": 4,
                        "kittySocketPath": "unix:/tmp/kitty-10",
                        "kittyPid": 10,
                        "state": "waiting",
                        "startTime": 888,
                    }
                ),
                encoding="utf-8",
            )
            with (
                patch.object(hook_mod, "SESSIONS_DIR", tmp_dir),
                patch.object(hook_mod.os, "kill", return_value=None),
                patch.object(hook_mod, "read_proc_info", return_value=("agy", "Z", 1, 888)),
            ):
                self.assertIsNone(hook_mod.find_existing_bridge_for_window("unix:/tmp/kitty-10", 4))


class TestKittySessionBridgeWatcher(unittest.TestCase):
    def test_on_focus_change_acknowledges_only_agy_completion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            kpid = os.getpid()
            comp_pid, ask_pid, input_pid, omp_pid = 6001, 6002, 6003, 6004
            for pid, reason in (
                (comp_pid, "completion"),
                (ask_pid, "ask_question"),
                (input_pid, "input"),
                (omp_pid, None),
            ):
                rec = {
                    "pid": pid,
                    "kittyWindowId": 7,
                    "kittySocketPath": f"unix:/tmp/kitty-{kpid}",
                    "kittyPid": kpid,
                    "state": "waiting",
                    "waitingSince": "2026-12-10T12:00:00Z",
                    "startTime": 100,
                }
                if reason:
                    rec["agyWaitReason"] = reason
                (tmp_dir / f"{pid}.json").write_text(json.dumps(rec), encoding="utf-8")

            win = type("Win", (), {"id": 7})()
            with (
                patch.object(watcher_mod, "SESSIONS_DIR", tmp_dir),
                patch.object(watcher_mod, "is_pid_alive", return_value=True),
                patch.object(watcher_mod, "read_proc_info", return_value=("proc", "S", 1, 100)),
            ):
                # focused=False is a no-op
                watcher_mod.on_focus_change(None, win, {"focused": False})
                self.assertEqual(
                    json.loads((tmp_dir / f"{comp_pid}.json").read_text(encoding="utf-8"))["state"],
                    "waiting",
                )
                # focused=True clears only completion wait
                watcher_mod.on_focus_change(None, win, {"focused": True})

            comp_after = json.loads((tmp_dir / f"{comp_pid}.json").read_text(encoding="utf-8"))
            self.assertEqual(comp_after["state"], "idle")
            self.assertNotIn("waitingSince", comp_after)
            self.assertNotIn("agyWaitReason", comp_after)

            for pid in (ask_pid, input_pid, omp_pid):
                self.assertEqual(
                    json.loads((tmp_dir / f"{pid}.json").read_text(encoding="utf-8"))["state"],
                    "waiting",
                )

    def test_on_close_and_reap_stale_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            kpid = os.getpid()
            closed_pid, other_live_pid, zombie_pid, reused_pid = 7001, 7002, 7003, 7004
            (tmp_dir / f"{closed_pid}.json").write_text(
                json.dumps(
                    {
                        "pid": closed_pid,
                        "kittyWindowId": 8,
                        "kittyPid": kpid,
                        "state": "waiting",
                        "startTime": 100,
                    }
                ),
                encoding="utf-8",
            )
            (tmp_dir / f"{other_live_pid}.json").write_text(
                json.dumps(
                    {
                        "pid": other_live_pid,
                        "kittyWindowId": 9,
                        "kittyPid": kpid,
                        "state": "working",
                        "startTime": 200,
                    }
                ),
                encoding="utf-8",
            )
            (tmp_dir / f"{zombie_pid}.json").write_text(
                json.dumps(
                    {
                        "pid": zombie_pid,
                        "kittyWindowId": 10,
                        "kittyPid": kpid,
                        "state": "waiting",
                        "startTime": 300,
                    }
                ),
                encoding="utf-8",
            )
            (tmp_dir / f".{zombie_pid}.lock").write_text("", encoding="utf-8")
            (tmp_dir / f"{reused_pid}.json").write_text(
                json.dumps(
                    {
                        "pid": reused_pid,
                        "kittyWindowId": 11,
                        "kittyPid": kpid,
                        "state": "waiting",
                        "startTime": 400,
                    }
                ),
                encoding="utf-8",
            )
            (tmp_dir / "7005.json").write_text("{corrupt", encoding="utf-8")

            def fake_kill(pid: int, _sig: int) -> None:
                if pid not in (closed_pid, other_live_pid, zombie_pid, reused_pid):
                    raise ProcessLookupError()

            def fake_proc_info(pid: int):
                if pid == closed_pid:
                    return ("agy", "S", 1, 100)
                if pid == other_live_pid:
                    return ("agy", "S", 1, 200)
                if pid == zombie_pid:
                    return ("agy", "Z", 1, 300)
                if pid == reused_pid:
                    return ("bash", "S", 1, 999)
                return None

            scheduled: list[tuple] = []
            win = type("Win", (), {"id": 8})()
            with (
                patch.object(watcher_mod, "SESSIONS_DIR", tmp_dir),
                patch.object(watcher_mod.os, "kill", side_effect=fake_kill),
                patch.object(watcher_mod, "read_proc_info", side_effect=fake_proc_info),
                patch.object(watcher_mod, "add_timer", side_effect=lambda cb, d, r: scheduled.append((cb, d, r)) or 1),
            ):
                watcher_mod.on_close(None, win, {})

            self.assertFalse((tmp_dir / f"{closed_pid}.json").exists())
            self.assertFalse((tmp_dir / f"{zombie_pid}.json").exists())
            self.assertFalse((tmp_dir / f".{zombie_pid}.lock").exists())
            self.assertFalse((tmp_dir / f"{reused_pid}.json").exists())
            self.assertFalse((tmp_dir / "7005.json").exists())
            self.assertTrue((tmp_dir / f"{other_live_pid}.json").exists())
            self.assertEqual(len(scheduled), 1)
            self.assertEqual(scheduled[0][1:], (watcher_mod._CLOSE_RECHECK_DELAY_S, False))

    def test_on_load_arms_single_timer_per_boss(self) -> None:
        class FakeBoss:
            active_window = None

        boss = FakeBoss()
        calls: list[tuple] = []
        with patch.object(watcher_mod, "add_timer", side_effect=lambda cb, d, r: calls.append((cb, d, r)) or 1):
            watcher_mod.on_load(boss, {})
            watcher_mod.on_load(boss, {})
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0][2])

    def test_nudge_agy_statusline_filters_non_agy_zombies_and_errors(self) -> None:
        with patch.object(watcher_mod.os, "kill") as kill_mock:
            with patch.object(watcher_mod, "read_proc_info", return_value=("agy", "S", 1, 100)):
                self.assertFalse(watcher_mod.nudge_agy_statusline(0))
                self.assertFalse(watcher_mod.nudge_agy_statusline(1))
                self.assertTrue(watcher_mod.nudge_agy_statusline(6100))
                kill_mock.assert_called_once_with(6100, signal.SIGWINCH)

            kill_mock.reset_mock()
            for info in (
                None,
                ("agy", "Z", 1, 100),
                ("agy", "X", 1, 100),
                ("omp", "S", 1, 100),
                ("bun", "S", 1, 100),
                ("proc", "S", 1, 100),
            ):
                with patch.object(watcher_mod, "read_proc_info", return_value=info):
                    self.assertFalse(watcher_mod.nudge_agy_statusline(6101))
            kill_mock.assert_not_called()

            with (
                patch.object(watcher_mod, "read_proc_info", return_value=("agy", "S", 1, 100)),
                patch.object(watcher_mod.os, "kill", side_effect=ProcessLookupError()),
            ):
                self.assertFalse(watcher_mod.nudge_agy_statusline(6102))

    def test_on_focus_change_nudges_only_idle_agy_after_acknowledging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            kpid = os.getpid()
            comp_pid, ask_pid, input_pid, working_pid, omp_pid = 6201, 6202, 6203, 6204, 6205
            records = (
                (comp_pid, "waiting", "completion"),
                (ask_pid, "waiting", "ask_question"),
                (input_pid, "waiting", "input"),
                (working_pid, "working", None),
                (omp_pid, "waiting", None),
            )
            for pid, state, reason in records:
                rec = {
                    "pid": pid,
                    "kittyWindowId": 12,
                    "kittySocketPath": f"unix:/tmp/kitty-{kpid}",
                    "kittyPid": kpid,
                    "state": state,
                    "startTime": 100,
                }
                if reason:
                    rec["agyWaitReason"] = reason
                (tmp_dir / f"{pid}.json").write_text(json.dumps(rec), encoding="utf-8")

            def fake_proc_info(pid: int):
                return ("omp" if pid == omp_pid else "agy", "S", 1, 100)

            win = type("Win", (), {"id": 12})()
            boss = type("Boss", (), {})()
            with (
                patch.object(watcher_mod, "SESSIONS_DIR", tmp_dir),
                patch.object(watcher_mod, "is_pid_alive", return_value=True),
                patch.object(watcher_mod, "read_proc_info", side_effect=fake_proc_info),
                patch.object(watcher_mod.os, "kill") as kill_mock,
            ):
                watcher_mod.on_focus_change(boss, win, {"focused": True})

            kill_mock.assert_called_once_with(comp_pid, signal.SIGWINCH)

    def test_periodic_sweep_nudges_idle_agy_on_count_change_or_ack(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            kpid = os.getpid()
            idle_pid, other_pid = 6301, 6302

            def write_rec(pid: int, win_id: int, state: str, reason: str | None = None) -> None:
                rec = {
                    "pid": pid,
                    "kittyWindowId": win_id,
                    "kittySocketPath": f"unix:/tmp/kitty-{kpid}",
                    "kittyPid": kpid,
                    "state": state,
                    "startTime": 100,
                }
                if reason:
                    rec["agyWaitReason"] = reason
                (tmp_dir / f"{pid}.json").write_text(json.dumps(rec), encoding="utf-8")

            write_rec(idle_pid, 15, "idle")
            write_rec(other_pid, 16, "waiting", "completion")

            active_win = type("Win", (), {"id": 15, "destroyed": False, "is_focused": True})()
            boss = type("Boss", (), {"active_window": active_win})()
            callbacks: list = []

            with patch.object(watcher_mod, "add_timer", side_effect=lambda cb, d, r: callbacks.append(cb) or 1):
                watcher_mod.on_load(boss, {})
            sweep = callbacks[0]

            with (
                patch.object(watcher_mod, "SESSIONS_DIR", tmp_dir),
                patch.object(watcher_mod, "is_pid_alive", return_value=True),
                patch.object(watcher_mod, "read_proc_info", return_value=("agy", "S", 1, 100)),
                patch.object(watcher_mod.os, "kill") as kill_mock,
            ):
                # 1. Initial sweep records signature without nudging
                sweep()
                kill_mock.assert_not_called()

                # 2. Unchanged counts on subsequent sweep do not nudge
                sweep()
                kill_mock.assert_not_called()

                # 3. Other session changes state -> nudges focused idle agy once
                write_rec(other_pid, 16, "idle")
                sweep()
                kill_mock.assert_called_once_with(idle_pid, signal.SIGWINCH)

                # 4. Subsequent unchanged sweep does not nudge again
                kill_mock.reset_mock()
                sweep()
                kill_mock.assert_not_called()

                # 5. Removing another session changes total -> nudges once
                (tmp_dir / f"{other_pid}.json").unlink()
                sweep()
                kill_mock.assert_called_once_with(idle_pid, signal.SIGWINCH)

                # 6. Working agy session is not nudged on count changes
                kill_mock.reset_mock()
                write_rec(idle_pid, 15, "working")
                write_rec(other_pid, 16, "waiting", "completion")
                sweep()
                kill_mock.assert_not_called()

            # 7. When acked > 0 during sweep, nudges immediately even on first sweep
            boss2 = type("Boss", (), {"active_window": active_win})()
            callbacks2: list = []
            with patch.object(watcher_mod, "add_timer", side_effect=lambda cb, d, r: callbacks2.append(cb) or 1):
                watcher_mod.on_load(boss2, {})
            sweep2 = callbacks2[0]
            write_rec(idle_pid, 15, "waiting", "completion")
            (tmp_dir / f"{other_pid}.json").unlink(missing_ok=True)
            with (
                patch.object(watcher_mod, "SESSIONS_DIR", tmp_dir),
                patch.object(watcher_mod, "is_pid_alive", return_value=True),
                patch.object(watcher_mod, "read_proc_info", return_value=("agy", "S", 1, 100)),
                patch.object(watcher_mod.os, "kill") as kill_mock,
            ):
                sweep2()
                kill_mock.assert_called_once_with(idle_pid, signal.SIGWINCH)

    def test_switcher_acknowledge_agy_completion_nudges_live_agy_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            comp_pid, idle_pid, omp_pid = 6401, 6402, 6403
            (tmp_dir / f"{comp_pid}.json").write_text(
                json.dumps({"pid": comp_pid, "state": "waiting", "agyWaitReason": "completion"}),
                encoding="utf-8",
            )
            (tmp_dir / f"{idle_pid}.json").write_text(
                json.dumps({"pid": idle_pid, "state": "idle"}),
                encoding="utf-8",
            )
            (tmp_dir / f"{omp_pid}.json").write_text(
                json.dumps({"pid": omp_pid, "state": "waiting", "agyWaitReason": "completion"}),
                encoding="utf-8",
            )

            with (
                patch.object(switcher_mod, "read_proc_info", return_value=("agy", "S", 1, 100)),
                patch.object(switcher_mod.os, "kill") as kill_mock,
            ):
                self.assertTrue(switcher_mod.acknowledge_agy_completion({"pid": comp_pid}, tmp_dir))
                kill_mock.assert_called_once_with(comp_pid, signal.SIGWINCH)

                kill_mock.reset_mock()
                self.assertFalse(switcher_mod.acknowledge_agy_completion({"pid": idle_pid}, tmp_dir))
                kill_mock.assert_not_called()

            with (
                patch.object(switcher_mod, "read_proc_info", return_value=("omp", "S", 1, 100)),
                patch.object(switcher_mod.os, "kill") as kill_mock,
            ):
                self.assertTrue(switcher_mod.acknowledge_agy_completion({"pid": omp_pid}, tmp_dir))
                kill_mock.assert_not_called()


class TestGenericStatusBadges(unittest.TestCase):
    def test_read_session_badges_filters_orders_sanitizes_and_renders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            badges_root = Path(tmp) / "badges"
            pid_dir = badges_root / "7701"
            pid_dir.mkdir(parents=True)

            # Corrupt JSON is skipped safely
            (pid_dir / "00_corrupt.json").write_text("{not json", encoding="utf-8")
            # Wrong PID is skipped
            (pid_dir / "01_wrong_pid.json").write_text(
                json.dumps({"pid": 9999, "startTime": 500, "text": "wrong"}),
                encoding="utf-8",
            )
            # Stale startTime is skipped
            (pid_dir / "02_stale.json").write_text(
                json.dumps({"pid": 7701, "startTime": 111, "text": "stale"}),
                encoding="utf-8",
            )
            # Order 20 with ANSI + newlines + long label gets sanitized and capped
            (pid_dir / "b_second.json").write_text(
                json.dumps(
                    {
                        "pid": 7701,
                        "startTime": 500,
                        "text": "\033[31msecond\n\tbadge\033[0m " + ("x" * 60),
                        "color": "green",
                        "order": 20,
                    }
                ),
                encoding="utf-8",
            )
            # Order 5 appears first
            (pid_dir / "a_first.json").write_text(
                json.dumps(
                    {
                        "pid": 7701,
                        "startTime": 500,
                        "text": "🐳 alpha",
                        "color": "blue",
                        "order": 5,
                    }
                ),
                encoding="utf-8",
            )

            badges = statusline_mod.read_session_badges(7701, 500, badges_root)
            self.assertEqual(len(badges), 2)
            self.assertEqual(statusline_mod.ANSI_RE.sub("", badges[0]), "🐳 alpha")
            plain_second = statusline_mod.ANSI_RE.sub("", badges[1])
            self.assertTrue(plain_second.startswith("second badge "))
            self.assertLessEqual(len(plain_second), 40)
            self.assertTrue(plain_second.endswith("…"))
            self.assertNotIn("\n", plain_second)
            self.assertNotIn("\033[31m", badges[1])
            self.assertIn(statusline_mod.C_GREEN, badges[1])

            # Integration through statusline.main()
            payload = {
                "terminal_width": 120,
                "cwd": tmp,
                "conversation_title": "Test",
                "cycle_mode": "default",
                "model": {"display_name": "Gemini 4 Neon", "effort": "high"},
            }
            out = io.StringIO()
            with (
                patch.object(statusline_mod, "BADGES_DIR", badges_root),
                patch.object(statusline_mod, "sync_session_bridge", return_value=None),
                patch.object(statusline_mod, "find_agy_process", return_value=(7701, 500)),
                patch.object(statusline_mod.sys, "stdin", io.StringIO(json.dumps(payload))),
                contextlib.redirect_stdout(out),
            ):
                statusline_mod.main()
            rendered = statusline_mod.ANSI_RE.sub("", out.getvalue())
            self.assertIn("🐳 alpha", rendered)

    def test_reap_stale_badges_cleans_dead_and_reused_pids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            badges_root = Path(tmp) / "badges"
            dead_dir = badges_root / "8101"
            reused_non_agy = badges_root / "8102"
            reused_agy_diff_start = badges_root / "8103"
            live_agy = badges_root / "8104"
            for d in (dead_dir, reused_non_agy, reused_agy_diff_start, live_agy):
                d.mkdir(parents=True)
            (dead_dir / "b.json").write_text(json.dumps({"pid": 8101, "startTime": 10}))
            (reused_non_agy / "b.json").write_text(json.dumps({"pid": 8102, "startTime": 10}))
            (reused_agy_diff_start / "b.json").write_text(json.dumps({"pid": 8103, "startTime": 10}))
            (live_agy / "b.json").write_text(json.dumps({"pid": 8104, "startTime": 999}))

            def fake_alive(pid: int) -> bool:
                return pid != 8101

            def fake_proc(pid: int):
                if pid == 8102:
                    return ("zsh", "S", 1, 10)
                if pid in (8103, 8104):
                    return ("agy", "S", 1, 999)
                return None

            with (
                patch.object(watcher_mod, "is_pid_alive", side_effect=fake_alive),
                patch.object(watcher_mod, "read_proc_info", side_effect=fake_proc),
            ):
                removed = watcher_mod.reap_stale_badges(badges_root)

            self.assertEqual(removed, 3)
            self.assertFalse(dead_dir.exists())
            self.assertFalse(reused_non_agy.exists())
            self.assertFalse(reused_agy_diff_start.exists())
            self.assertTrue((live_agy / "b.json").exists())

    def test_reap_stale_effort_cleans_dead_reused_and_corrupt_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            effort_dir = Path(tmp) / "effort"
            effort_dir.mkdir(parents=True)

            dead_file = effort_dir / "9101.json"
            reused_non_agy = effort_dir / "9102.json"
            reused_agy_diff_start = effort_dir / "9103.json"
            corrupt_file = effort_dir / "9104.json"
            live_file = effort_dir / "9105.json"
            dotfile = effort_dir / ".settings_baseline.json"

            dead_file.write_text(json.dumps({"pid": 9101, "startTime": 10}))
            reused_non_agy.write_text(json.dumps({"pid": 9102, "startTime": 10}))
            reused_agy_diff_start.write_text(json.dumps({"pid": 9103, "startTime": 10}))
            corrupt_file.write_text("{corrupt")
            live_file.write_text(json.dumps({"pid": 9105, "startTime": 999}))
            dotfile.write_text(json.dumps({"leases": {}}))

            def fake_alive(pid: int) -> bool:
                return pid != 9101

            def fake_proc(pid: int):
                if pid == 9102:
                    return ("zsh", "S", 1, 10)
                if pid in (9103, 9105):
                    return ("agy", "S", 1, 999)
                return None

            with (
                patch.object(watcher_mod, "is_pid_alive", side_effect=fake_alive),
                patch.object(watcher_mod, "read_proc_info", side_effect=fake_proc),
            ):
                removed = watcher_mod.reap_stale_effort(effort_dir)

            self.assertEqual(removed, 4)
            self.assertFalse(dead_file.exists())
            self.assertFalse(reused_non_agy.exists())
            self.assertFalse(reused_agy_diff_start.exists())
            self.assertFalse(corrupt_file.exists())
            self.assertTrue(live_file.exists())
            self.assertTrue(dotfile.exists())


class _FakeWin:
    def __init__(self, win_id: int, *, destroyed: bool = False) -> None:
        self.id = win_id
        self.destroyed = destroyed


class _FakeTab:
    def __init__(
        self,
        tab_id: int,
        windows: list[_FakeWin],
        *,
        active_window: _FakeWin | None = None,
        name: str = "",
    ) -> None:
        self.id = tab_id
        self.windows = windows
        self.active_window = active_window if active_window is not None else (windows[0] if windows else None)
        self.name = name
        self.set_title_calls: list[str] = []

    def set_title(self, title: str) -> None:
        self.name = title or ""
        self.set_title_calls.append(self.name)


class TestKittyTabTitleSync(unittest.TestCase):
    def test_statusline_persists_conversation_title_and_notifies_only_on_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            agy_pid = 9101
            env = {
                "KITTY_WINDOW_ID": "21",
                "KITTY_LISTEN_ON": "unix:/tmp/kitty-9001",
                "KITTY_PID": "9001",
            }
            with (
                patch.dict(os.environ, env, clear=False),
                patch.object(statusline_mod, "SESSIONS_DIR", tmp_dir),
                patch.object(statusline_mod, "find_agy_process", return_value=(agy_pid, 321)),
                patch.object(statusline_mod, "query_kitty_focused", return_value=True),
                patch.object(statusline_mod, "is_pid_alive", return_value=True),
                patch.object(statusline_mod, "read_proc_info", return_value=("agy", "S", 1, 321)),
                patch.object(statusline_mod, "notify_kitty_title_change", return_value=True) as notify_mock,
            ):
                # 1. Initial empty title -> no notification
                statusline_mod.sync_session_bridge({"agent_state": "idle", "cwd": "/tmp"})
                notify_mock.assert_not_called()
                saved = json.loads((tmp_dir / f"{agy_pid}.json").read_text(encoding="utf-8"))
                self.assertEqual(saved["conversationTitle"], "")

                # 2. First real subject (with ANSI + whitespace) -> normalized & notified
                statusline_mod.sync_session_bridge(
                    {
                        "agent_state": "working",
                        "cwd": "/tmp",
                        "conversation_title": "\033[31m  Auth\n\tRefactor  \033[0m",
                    }
                )
                notify_mock.assert_called_once_with("unix:/tmp/kitty-9001", 21, "Auth Refactor")
                saved = json.loads((tmp_dir / f"{agy_pid}.json").read_text(encoding="utf-8"))
                self.assertEqual(saved["conversationTitle"], "Auth Refactor")

                # 3. Unchanged title -> no duplicate notification
                notify_mock.reset_mock()
                statusline_mod.sync_session_bridge(
                    {
                        "agent_state": "idle",
                        "cwd": "/tmp",
                        "conversation_title": "Auth Refactor",
                    }
                )
                notify_mock.assert_not_called()

                # 4. Rename -> notified with new title
                statusline_mod.sync_session_bridge(
                    {
                        "agent_state": "idle",
                        "cwd": "/tmp",
                        "conversation_title": "Kitty Tab Fix",
                    }
                )
                notify_mock.assert_called_once_with("unix:/tmp/kitty-9001", 21, "Kitty Tab Fix")

                # 5. Cleared (/clear) -> notified with ""
                notify_mock.reset_mock()
                statusline_mod.sync_session_bridge(
                    {
                        "agent_state": "idle",
                        "cwd": "/tmp",
                        "conversation_title": "",
                    }
                )
                notify_mock.assert_called_once_with("unix:/tmp/kitty-9001", 21, "")
                saved = json.loads((tmp_dir / f"{agy_pid}.json").read_text(encoding="utf-8"))
                self.assertEqual(saved["conversationTitle"], "")

    def test_hook_preserves_conversation_title_across_events(self) -> None:
        env = {
            "KITTY_WINDOW_ID": "4",
            "KITTY_LISTEN_ON": "unix:/tmp/kitty-10",
            "KITTY_PID": "10",
        }
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            agy_pid = 9102
            (tmp_dir / f"{agy_pid}.json").write_text(
                json.dumps(
                    {
                        "pid": agy_pid,
                        "sessionName": "✦ Keep Title",
                        "conversationTitle": "Keep Title",
                        "kittyWindowId": 4,
                        "kittySocketPath": "unix:/tmp/kitty-10",
                        "kittyPid": 10,
                        "state": "idle",
                        "cwd": "/tmp",
                        "startTime": 777,
                    }
                ),
                encoding="utf-8",
            )
            for payload in (
                {"hookEventName": "PreToolUse", "cwd": "/tmp"},
                {"hookEventName": "PostToolUse", "cwd": "/tmp"},
                {"hookEventName": "Stop", "cwd": "/tmp"},
            ):
                buf = io.StringIO()
                with (
                    patch.dict(os.environ, env, clear=False),
                    patch.object(hook_mod, "SESSIONS_DIR", tmp_dir),
                    patch.object(hook_mod, "find_agy_process", return_value=(agy_pid, 777)),
                    patch.object(hook_mod, "query_kitty_focused", return_value=False),
                    patch.object(hook_mod, "read_proc_info", return_value=("agy", "S", 1, 777)),
                    patch.object(hook_mod.sys, "stdin", io.StringIO(json.dumps(payload))),
                    contextlib.redirect_stdout(buf),
                ):
                    hook_mod.main()
                saved = json.loads((tmp_dir / f"{agy_pid}.json").read_text(encoding="utf-8"))
                self.assertEqual(saved["conversationTitle"], "Keep Title")

    def test_watcher_sync_tab_titles_lifecycle_splits_and_manual_rename(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            kitty_pid = 9200

            def write_session(
                pid: int,
                win_id: int,
                title: str | None,
                *,
                updated_at: str = "2026-12-17T16:00:00Z",
                kpid: int = kitty_pid,
            ) -> None:
                rec: dict[str, object] = {
                    "pid": pid,
                    "sessionName": f"✦ {title}" if title else "✦ repo",
                    "kittyWindowId": win_id,
                    "kittySocketPath": f"unix:/tmp/kitty-{kpid}",
                    "kittyPid": kpid,
                    "state": "idle",
                    "cwd": "/tmp/repo",
                    "updatedAt": updated_at,
                    "startTime": 100,
                }
                if title is not None:
                    rec["conversationTitle"] = title
                (tmp_dir / f"{pid}.json").write_text(json.dumps(rec), encoding="utf-8")

            w_agy_1 = _FakeWin(1)
            w_zsh_1 = _FakeWin(2)
            w_agy_2a = _FakeWin(3)
            w_agy_2b = _FakeWin(4)
            w_other = _FakeWin(5)

            tab1 = _FakeTab(101, [w_agy_1, w_zsh_1], active_window=w_zsh_1)
            tab2 = _FakeTab(102, [w_agy_2a, w_agy_2b], active_window=w_agy_2b)
            tab3 = _FakeTab(103, [w_other])
            boss = type("Boss", (), {"all_tabs": [tab1, tab2, tab3]})()

            write_session(9201, 1, "Hero Layout", updated_at="2026-12-17T16:00:01Z")
            write_session(9202, 3, "Older Split", updated_at="2026-12-17T16:00:02Z")
            write_session(9203, 4, "Active Split", updated_at="2026-12-17T16:00:03Z")
            # Different kittyPid must be ignored
            write_session(9204, 5, "Other Kitty", kpid=9999)

            with (
                patch.object(watcher_mod, "SESSIONS_DIR", tmp_dir),
                patch.object(watcher_mod, "is_pid_alive", return_value=True),
                patch.object(watcher_mod, "read_proc_info", return_value=("agy", "S", 1, 100)),
            ):
                # 1. Sets tab1 (even with zsh split active) and prefers active agy in tab2
                changed = watcher_mod.sync_tab_titles(boss, kitty_pid)
                self.assertEqual(changed, 2)
                self.assertEqual(tab1.name, "Hero Layout")
                self.assertEqual(tab2.name, "Active Split")
                self.assertEqual(tab3.name, "")

                # 2. If active agy has empty title, falls back to latest non-empty agy in same tab
                write_session(9203, 4, "", updated_at="2026-12-17T16:00:04Z")
                watcher_mod.sync_tab_titles(boss, kitty_pid)
                self.assertEqual(tab2.name, "Older Split")

                # 3. Manual user rename on tab1 is preserved and never overwritten
                tab1.set_title("Custom Tab")
                write_session(9201, 1, "Renamed In Agy", updated_at="2026-12-17T16:00:05Z")
                watcher_mod.sync_tab_titles(boss, kitty_pid)
                self.assertEqual(tab1.name, "Custom Tab")

                # 4. Clearing manual rename back to "" resumes auto-titling
                tab1.set_title("")
                watcher_mod.sync_tab_titles(boss, kitty_pid)
                self.assertEqual(tab1.name, "Renamed In Agy")

                # 5. Clearing conversationTitle (/clear) resets tab title back to ""
                write_session(9201, 1, "", updated_at="2026-12-17T16:00:06Z")
                watcher_mod.sync_tab_titles(boss, kitty_pid)
                self.assertEqual(tab1.name, "")

                # 6. Closing tab2 prunes its entry from _hyperagy_auto_tab_title_by_tab
                boss.all_tabs = [tab1, tab3]
                watcher_mod.sync_tab_titles(boss, kitty_pid)
                self.assertNotIn(102, boss._hyperagy_auto_tab_title_by_tab)

    def test_watcher_user_var_and_title_change_hooks(self) -> None:
        boss = type("Boss", (), {"all_tabs": []})()
        with (
            patch.object(watcher_mod, "sync_tab_titles") as sync_mock,
            patch.object(watcher_mod, "reap_stale_sessions") as reap_mock,
            patch.object(watcher_mod.os, "getpid", return_value=4444),
        ):
            watcher_mod.on_set_user_var(boss, None, {"key": "other_var", "value": "x"})
            sync_mock.assert_not_called()

            watcher_mod.on_set_user_var(boss, None, {"key": "hyperagy_title", "value": "Topic"})
            sync_mock.assert_called_once_with(boss, 4444)

            sync_mock.reset_mock()
            watcher_mod.on_title_change(boss, None, {"title": "zsh", "from_child": True})
            reap_mock.assert_called_once_with()
            sync_mock.assert_called_once_with(boss, 4444)


class TestWatcherAgyThemeSync(unittest.TestCase):
    def _make_theme_window(
        self,
        win_id: int,
        *,
        cmdline: list[str] | None = None,
        foreground_processes: list[dict[str, object]] | None = None,
        destroyed: bool = False,
    ):
        profile = object()
        screen = type("Screen", (), {"color_profile": profile})()
        child = type(
            "Child",
            (),
            {
                "cmdline": cmdline or ["/usr/bin/zsh"],
                "foreground_processes": foreground_processes or [],
            },
        )()
        refresh_calls: list[bool] = []

        def refresh() -> None:
            refresh_calls.append(True)

        win = type(
            "ThemeWin",
            (),
            {
                "id": win_id,
                "screen": screen,
                "child": child,
                "destroyed": destroyed,
                "refresh": staticmethod(refresh),
                "_refresh_calls": refresh_calls,
            },
        )()
        return win

    def _make_boss(self, windows: list[object]):
        startup = {
            "color1": 0x9B7CB6,
            "color2": 0xA58BB8,
            "color3": 0x8D63AB,
        }
        return type(
            "ThemeBoss",
            (),
            {
                "all_windows": windows,
                "color_settings_at_startup": startup,
            },
        )()

    def test_applies_theme_for_shell_and_direct_agy_launches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            theme = Path(tmp) / "agy-sakura.conf"
            theme.write_text("# comment\ncolor1 #D9779B\ncolor2 #8CD69F\n", encoding="utf-8")

            w_shell = self._make_theme_window(
                1,
                cmdline=["/usr/bin/zsh"],
                foreground_processes=[{"cmdline": ["agy", "--model", "x"]}],
            )
            w_direct = self._make_theme_window(
                2,
                cmdline=["/home/daap/.local/bin/agy"],
                foreground_processes=[],
            )
            w_plain = self._make_theme_window(
                3,
                cmdline=["/usr/bin/zsh"],
                foreground_processes=[{"cmdline": ["ls"]}],
            )
            boss = self._make_boss([w_shell, w_direct, w_plain])
            patches: list[tuple[dict, tuple, tuple, bool]] = []

            def fake_patch(spec, tbc, profiles, configured=False):
                patches.append((dict(spec), tuple(tbc), tuple(profiles), configured))

            with (
                patch.object(watcher_mod, "AGY_THEME_PATH", theme),
                patch.object(watcher_mod, "parse_colors", None),
                patch.object(watcher_mod, "patch_color_profiles", side_effect=fake_patch),
                patch.dict(watcher_mod._AGY_THEME_CACHE, {}, clear=True),
            ):
                updated = watcher_mod.sync_all_agy_window_themes(boss)

            self.assertEqual(updated, 2)
            self.assertEqual(len(patches), 2)
            expected_colors = {"color1": 0xD9779B, "color2": 0x8CD69F}
            self.assertEqual(patches[0], (expected_colors, (), (w_shell.screen.color_profile,), False))
            self.assertEqual(patches[1], (expected_colors, (), (w_direct.screen.color_profile,), False))
            self.assertEqual(len(w_shell._refresh_calls), 1)
            self.assertEqual(len(w_direct._refresh_calls), 1)
            self.assertEqual(len(w_plain._refresh_calls), 0)

    def test_restores_only_exited_agy_window_without_touching_sibling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            theme = Path(tmp) / "agy-sakura.conf"
            theme.write_text("color1 #D9779B\ncolor2 #8CD69F\n", encoding="utf-8")

            w_one = self._make_theme_window(
                1,
                foreground_processes=[{"cmdline": ["agy"]}],
            )
            w_two = self._make_theme_window(
                2,
                foreground_processes=[{"cmdline": ["agy"]}],
            )
            boss = self._make_boss([w_one, w_two])
            patches: list[tuple[dict, tuple, tuple, bool]] = []

            def fake_patch(spec, tbc, profiles, configured=False):
                patches.append((dict(spec), tuple(tbc), tuple(profiles), configured))

            with (
                patch.object(watcher_mod, "AGY_THEME_PATH", theme),
                patch.object(watcher_mod, "parse_colors", None),
                patch.object(watcher_mod, "patch_color_profiles", side_effect=fake_patch),
                patch.dict(watcher_mod._AGY_THEME_CACHE, {}, clear=True),
            ):
                watcher_mod.sync_all_agy_window_themes(boss)
                patches.clear()

                # First agy exits; second stays running.
                w_one.child.foreground_processes = []
                updated = watcher_mod.sync_all_agy_window_themes(boss)

            self.assertEqual(updated, 1)
            self.assertEqual(len(patches), 1)
            self.assertEqual(
                patches[0],
                (
                    {"color1": 0x9B7CB6, "color2": 0xA58BB8},
                    (),
                    (w_one.screen.color_profile,),
                    False,
                ),
            )
            self.assertNotIn(1, boss._hyperagy_agy_themed_wins)
            self.assertIn(2, boss._hyperagy_agy_themed_wins)

    def test_on_cmd_startstop_applies_immediately_and_restores_on_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            theme = Path(tmp) / "agy-sakura.conf"
            theme.write_text("color1 #D9779B\n", encoding="utf-8")

            win = self._make_theme_window(10, cmdline=["/usr/bin/zsh"])
            boss = self._make_boss([win])
            patches: list[tuple[dict, tuple, tuple, bool]] = []

            def fake_patch(spec, tbc, profiles, configured=False):
                patches.append((dict(spec), tuple(tbc), tuple(profiles), configured))

            with (
                patch.object(watcher_mod, "AGY_THEME_PATH", theme),
                patch.object(watcher_mod, "parse_colors", None),
                patch.object(watcher_mod, "patch_color_profiles", side_effect=fake_patch),
                patch.dict(watcher_mod._AGY_THEME_CACHE, {}, clear=True),
            ):
                watcher_mod.on_cmd_startstop(
                    boss,
                    win,
                    {"is_start": True, "cmdline": "FOO=1 command agy --resume abc"},
                )
                self.assertEqual(len(patches), 1)
                self.assertEqual(patches[0][0], {"color1": 0xD9779B})
                self.assertIn(10, boss._hyperagy_agy_themed_wins)

                watcher_mod.on_cmd_startstop(
                    boss,
                    win,
                    {"is_start": False, "cmdline": "agy --resume abc"},
                )
                self.assertEqual(len(patches), 2)
                self.assertEqual(patches[1][0], {"color1": 0x9B7CB6})
                self.assertNotIn(10, boss._hyperagy_agy_themed_wins)

    def test_on_close_cleans_up_only_closed_window_tracking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            w_one = self._make_theme_window(1, foreground_processes=[{"cmdline": ["agy"]}])
            w_two = self._make_theme_window(2, foreground_processes=[{"cmdline": ["agy"]}])
            boss = self._make_boss([w_one, w_two])
            boss._hyperagy_agy_themed_wins = {1: (100, ("color1",)), 2: (100, ("color1",))}

            with (
                patch.object(watcher_mod, "SESSIONS_DIR", tmp_dir),
                patch.object(watcher_mod, "BADGES_DIR", tmp_dir / "badges"),
                patch.object(watcher_mod, "EFFORT_DIR", tmp_dir / "effort"),
                patch.object(watcher_mod, "add_timer", None),
            ):
                watcher_mod.on_close(boss, w_one, {})

            self.assertNotIn(1, boss._hyperagy_agy_themed_wins)
            self.assertIn(2, boss._hyperagy_agy_themed_wins)

    def test_missing_theme_file_is_graceful_noop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "does-not-exist.conf"
            win = self._make_theme_window(1, cmdline=["agy"])
            boss = self._make_boss([win])
            patches: list[object] = []

            with (
                patch.object(watcher_mod, "AGY_THEME_PATH", missing),
                patch.object(watcher_mod, "patch_color_profiles", side_effect=lambda *a: patches.append(a)),
                patch.dict(watcher_mod._AGY_THEME_CACHE, {}, clear=True),
            ):
                self.assertFalse(watcher_mod.sync_agy_window_theme(boss, win))
                self.assertEqual(patches, [])

    def test_hot_reloads_theme_when_mtime_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            theme = Path(tmp) / "agy-sakura.conf"
            theme.write_text("color1 #D9779B\n", encoding="utf-8")
            os.utime(theme, ns=(1_000_000_000, 1_000_000_000))

            win = self._make_theme_window(1, cmdline=["agy"])
            boss = self._make_boss([win])
            patches: list[dict] = []

            def fake_patch(spec, _tbc, _profiles, _configured=False):
                patches.append(dict(spec))

            with (
                patch.object(watcher_mod, "AGY_THEME_PATH", theme),
                patch.object(watcher_mod, "parse_colors", None),
                patch.object(watcher_mod, "patch_color_profiles", side_effect=fake_patch),
                patch.dict(watcher_mod._AGY_THEME_CACHE, {}, clear=True),
            ):
                self.assertTrue(watcher_mod.sync_agy_window_theme(boss, win))
                # Unchanged mtime is a no-op
                self.assertFalse(watcher_mod.sync_agy_window_theme(boss, win))
                self.assertEqual(len(patches), 1)

                # Updated file with newer mtime reloads and reapplies
                theme.write_text("color1 #112233\n", encoding="utf-8")
                os.utime(theme, ns=(2_000_000_000, 2_000_000_000))
                self.assertTrue(watcher_mod.sync_agy_window_theme(boss, win))
                self.assertEqual(patches, [{"color1": 0xD9779B}, {"color1": 0x112233}])


if __name__ == "__main__":
    unittest.main()
