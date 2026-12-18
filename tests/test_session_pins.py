from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
import types
import unittest
from unittest.mock import patch


def _load_module(name: str, rel_path: str):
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


pins_mod = _load_module("session_pins", "agy/session_pins.py")
pin_hook_mod = _load_module("pin_hook", "agy/pin-hook.py")
statusline_mod = _load_module("pin_statusline", "agy/statusline.py")
switcher_mod = _load_module("pin_switcher", "kitty/session-bridge-switcher.py")
resume_mod = _load_module("resume_overlay", "kitty/resume_overlay.py")
app_shortcut_mod = _load_module("pin_app_shortcut", "kitty/app_shortcut.py")


def _create_summaries_db(db_path: Path, rows: list[tuple]) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE conversation_summaries (
                conversation_id TEXT PRIMARY KEY,
                title TEXT NOT NULL DEFAULT "",
                preview TEXT NOT NULL DEFAULT "",
                step_count INTEGER NOT NULL DEFAULT 0,
                last_modified_time DATETIME NOT NULL,
                workspace_uris TEXT NOT NULL,
                parent_conversation_id TEXT NOT NULL DEFAULT "",
                nesting_depth INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.executemany(
            """
            INSERT INTO conversation_summaries (
                conversation_id, title, preview, step_count,
                last_modified_time, workspace_uris, parent_conversation_id, nesting_depth
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()
    finally:
        conn.close()


class TestSessionPinsStore(unittest.TestCase):
    def test_toggle_set_unpin_dedup_corrupt_and_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pins_file = Path(tmp) / "session-pins.json"

            # Missing / corrupt / non-array recovers cleanly
            self.assertEqual(pins_mod.load_pinned_ids(pins_file), [])
            pins_file.write_text("{broken json", encoding="utf-8")
            self.assertEqual(pins_mod.load_pinned_ids(pins_file), [])
            pins_file.write_text('{"a": 1}', encoding="utf-8")
            self.assertEqual(pins_mod.load_pinned_ids(pins_file), [])

            # Dedup & clean strings
            pins_file.write_text('["id-1", 42, "", "id-1", " id-2 "]', encoding="utf-8")
            self.assertEqual(pins_mod.load_pinned_ids(pins_file), ["id-1", "id-2"])

            # Toggle on/off
            self.assertTrue(pins_mod.toggle_pin("id-3", pins_file))
            self.assertTrue(pins_mod.is_pinned("id-3", pins_file))
            self.assertEqual(stat.S_IMODE(pins_file.stat().st_mode), 0o600)

            self.assertFalse(pins_mod.toggle_pin("id-3", pins_file))
            self.assertFalse(pins_mod.is_pinned("id-3", pins_file))

            # set_pinned & unpin return change state
            self.assertTrue(pins_mod.set_pinned("id-4", True, pins_file))
            self.assertFalse(pins_mod.set_pinned("id-4", True, pins_file))
            self.assertTrue(pins_mod.unpin("id-4", pins_file))
            self.assertFalse(pins_mod.unpin("id-4", pins_file))

    def test_sort_pinned_first_and_all_pins_union(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            agy_pins = Path(tmp) / "agy.json"
            omp_pins = Path(tmp) / "omp.json"
            agy_pins.write_text('["a1", "a2"]', encoding="utf-8")
            omp_pins.write_text('["o1"]', encoding="utf-8")

            self.assertEqual(
                pins_mod.load_all_pinned_set(agy_pins, omp_pins),
                {"a1", "a2", "o1"},
            )
            items = ["u1", "a2", "u2", "a1", "u3"]
            sorted_items = pins_mod.sort_pinned_first(
                items, lambda x: x, {"a1", "a2"}
            )
            self.assertEqual(sorted_items, ["a2", "a1", "u1", "u2", "u3"])

    def test_read_annotations_and_list_conversations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            db_path = tmp_dir / "conversation_summaries.db"
            pins_path = tmp_dir / "session-pins.json"
            ann_dir = tmp_dir / "annotations"
            ann_dir.mkdir()
            ws_a = tmp_dir / "proj-a"
            ws_b = tmp_dir / "proj-b"
            ws_a.mkdir()
            ws_b.mkdir()
            sub_a = ws_a / "sub"
            sub_a.mkdir()

            _create_summaries_db(
                db_path,
                [
                    ("11111111-aaaa-0000-0000-000000000001", "First A", "preview 1", 10, "2026-12-18 10:00:00+00:00", json.dumps([f"file://{ws_a}"]), "", 0),
                    ("22222222-bbbb-0000-0000-000000000002", "", "Line one\nLine two", 20, "2026-12-18 12:00:00+00:00", json.dumps([f"file://{ws_a}"]), "", 0),
                    ("33333333-cccc-0000-0000-000000000003", "Archived A", "arch", 5, "2026-12-18 13:00:00+00:00", json.dumps([f"file://{ws_a}"]), "", 0),
                    ("44444444-dddd-0000-0000-000000000004", "Subagent", "sub", 4, "2026-12-18 14:00:00+00:00", json.dumps([f"file://{ws_a}"]), "11111111-aaaa-0000-0000-000000000001", 1),
                    ("55555555-eeee-0000-0000-000000000005", "Other B", "other", 8, "2026-12-18 15:00:00+00:00", json.dumps([f"file://{ws_b}"]), "", 0),
                ],
            )
            (ann_dir / "22222222-bbbb-0000-0000-000000000002.pbtxt").write_text(
                'title:"Renamed \\"Two\\"" pinned:true', encoding="utf-8"
            )
            (ann_dir / "33333333-cccc-0000-0000-000000000003.pbtxt").write_text(
                'title:"Archived A" archived:true', encoding="utf-8"
            )
            pins_mod.set_pinned("11111111-aaaa-0000-0000-000000000001", True, pins_path)

            # Current folder (including subfolder match) -> pinned First A comes before newer Renamed "Two", excludes Archived & Subagent & Other B
            folder_items = pins_mod.list_conversations(
                cwd=str(sub_a),
                all_workspaces=False,
                db_path=db_path,
                pins_path=pins_path,
                annotations_dir=ann_dir,
            )
            self.assertEqual(
                [item.id for item in folder_items],
                [
                    "11111111-aaaa-0000-0000-000000000001",
                    "22222222-bbbb-0000-0000-000000000002",
                ],
            )
            self.assertTrue(folder_items[0].pinned)
            self.assertEqual(folder_items[1].title, 'Renamed "Two"')

            # All workspaces includes Other B (unpinned, sorted after pinned First A)
            all_items = pins_mod.list_conversations(
                cwd=str(ws_a),
                all_workspaces=True,
                db_path=db_path,
                pins_path=pins_path,
                annotations_dir=ann_dir,
            )
            self.assertEqual(
                [item.id for item in all_items],
                [
                    "11111111-aaaa-0000-0000-000000000001",
                    "55555555-eeee-0000-0000-000000000005",
                    "22222222-bbbb-0000-0000-000000000002",
                ],
            )

    def test_resolve_conversation_id_exact_prefix_ambiguous_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "db.sqlite"
            pins_path = Path(tmp) / "pins.json"
            _create_summaries_db(
                db_path,
                [
                    ("abc11111-0000", "One", "", 1, "2026-12-18 10:00:00+00:00", "[]", "", 0),
                    ("abc22222-0000", "Two", "", 1, "2026-12-18 11:00:00+00:00", "[]", "", 0),
                    ("def99999-0000", "Three", "", 1, "2026-12-18 12:00:00+00:00", "[]", "", 0),
                ],
            )
            self.assertEqual(
                pins_mod.resolve_conversation_id("ABC11111-0000", db_path=db_path, pins_path=pins_path),
                ("abc11111-0000", None),
            )
            self.assertEqual(
                pins_mod.resolve_conversation_id("def9", db_path=db_path, pins_path=pins_path),
                ("def99999-0000", None),
            )
            cid, err = pins_mod.resolve_conversation_id("abc", db_path=db_path, pins_path=pins_path)
            self.assertIsNone(cid)
            self.assertIn("ambiguous", err or "")
            cid2, err2 = pins_mod.resolve_conversation_id("zzz", db_path=db_path, pins_path=pins_path)
            self.assertIsNone(cid2)
            self.assertIn("not found", err2 or "")

    def test_sync_agy_annotation_pin_and_cli(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(pins_mod.sync_agy_annotation_pin("cid-1", True))

        class _FakeResp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        captured: dict[str, object] = {}

        def fake_urlopen(req, timeout=0.5):
            captured["url"] = req.full_url
            captured["headers"] = dict(req.header_items())
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return _FakeResp()

        with (
            patch.dict(
                os.environ,
                {
                    "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:4321",
                    "ANTIGRAVITY_CSRF_TOKEN": "tok-xyz",
                },
                clear=False,
            ),
            patch.object(pins_mod.urllib.request, "urlopen", side_effect=fake_urlopen),
        ):
            self.assertTrue(pins_mod.sync_agy_annotation_pin("cid-1", True))

        self.assertEqual(
            captured["url"],
            "http://127.0.0.1:4321/product.v1.ConversationService/UpdateConversation",
        )
        self.assertEqual(
            captured["body"],
            {"conversationId": "cid-1", "annotations": {"pinned": True}},
        )

        with tempfile.TemporaryDirectory() as tmp:
            pins_file = Path(tmp) / "pins.json"
            with patch.dict(
                os.environ,
                {
                    "HYPERAGY_PINS_FILE": str(pins_file),
                    "ANTIGRAVITY_CONVERSATION_ID": "conv-cli-1",
                    "ANTIGRAVITY_LS_ADDRESS": "",
                    "ANTIGRAVITY_CSRF_TOKEN": "",
                },
                clear=False,
            ):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = pins_mod.main(["toggle"])
                self.assertEqual(rc, 0)
                self.assertIn("pinned", buf.getvalue().lower())
                self.assertTrue(pins_mod.is_pinned("conv-cli-1", pins_file))


class TestPinHookSkillsAndConfig(unittest.TestCase):
    def test_parse_pin_command_direct_and_skill_sentinel(self) -> None:
        self.assertEqual(pin_hook_mod.parse_pin_command("/pin"), ("pin", ""))
        self.assertEqual(pin_hook_mod.parse_pin_command("  /PIN  abc123  "), ("pin", "abc123"))
        self.assertEqual(pin_hook_mod.parse_pin_command("/unpin"), ("unpin", ""))
        self.assertEqual(pin_hook_mod.parse_pin_command("/unpin xyz"), ("unpin", "xyz"))
        self.assertIsNone(pin_hook_mod.parse_pin_command("hello world"))

        expanded_pin = (Path(__file__).resolve().parent.parent / "agy/skills/pin/SKILL.md").read_text(
            encoding="utf-8"
        )
        self.assertEqual(pin_hook_mod.parse_pin_command(expanded_pin), ("pin", ""))
        self.assertEqual(
            pin_hook_mod.parse_pin_command(expanded_pin + "\nArguments: target-99"),
            ("pin", "target-99"),
        )
        expanded_unpin = (Path(__file__).resolve().parent.parent / "agy/skills/unpin/SKILL.md").read_text(
            encoding="utf-8"
        )
        self.assertEqual(
            pin_hook_mod.parse_pin_command(expanded_unpin + "\ntarget-88"),
            ("unpin", "target-88"),
        )

    def test_evaluate_hook_behavior_and_strict_schema(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            pins_path = tmp_dir / "session-pins.json"
            db_path = tmp_dir / "db.sqlite"
            _create_summaries_db(
                db_path,
                [("conv-other-1234", "Other", "", 1, "2026-12-18 10:00:00+00:00", "[]", "", 0)],
            )
            synced: list[tuple[str, bool]] = []
            nudged: list[bool] = []

            # invocationNum != 0 is ignored
            self.assertEqual(
                pin_hook_mod.evaluate_hook(
                    {
                        "invocationNum": 1,
                        "lastUserInput": "/pin",
                        "conversationId": "conv-cur",
                    },
                    pins_path=pins_path,
                    db_path=db_path,
                ),
                {},
            )

            # Pin current session
            res1 = pin_hook_mod.evaluate_hook(
                {
                    "invocationNum": 0,
                    "lastUserInput": "/pin",
                    "conversationId": "conv-cur",
                },
                pins_path=pins_path,
                db_path=db_path,
                sync_fn=lambda cid, val: synced.append((cid, val)) or True,
                nudge_fn=lambda: nudged.append(True),
            )
            self.assertEqual(res1["terminationBehavior"], "terminate")
            self.assertEqual(set(res1.keys()), {"injectSteps", "terminationBehavior"})
            md1 = res1["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("pinned", md1.lower())
            self.assertTrue(pins_mod.is_pinned("conv-cur", pins_path))
            self.assertEqual(synced[-1], ("conv-cur", True))
            self.assertEqual(len(nudged), 1)

            # Unpin current session via /unpin
            res2 = pin_hook_mod.evaluate_hook(
                {
                    "invocationNum": 0,
                    "lastUserInput": "/unpin",
                    "conversationId": "conv-cur",
                },
                pins_path=pins_path,
                db_path=db_path,
                sync_fn=lambda cid, val: synced.append((cid, val)) or True,
                nudge_fn=lambda: nudged.append(True),
            )
            self.assertEqual(res2["terminationBehavior"], "terminate")
            self.assertFalse(pins_mod.is_pinned("conv-cur", pins_path))
            self.assertEqual(synced[-1], ("conv-cur", False))

            # Unpin when already unpinned -> does not sync again
            res3 = pin_hook_mod.evaluate_hook(
                {
                    "invocationNum": 0,
                    "lastUserInput": "/unpin",
                    "conversationId": "conv-cur",
                },
                pins_path=pins_path,
                db_path=db_path,
                sync_fn=lambda cid, val: synced.append((cid, val)) or True,
                nudge_fn=lambda: nudged.append(True),
            )
            self.assertIn(
                "not pinned",
                res3["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"].lower(),
            )
            self.assertEqual(len(synced), 2)

            # Pin another session by prefix
            res4 = pin_hook_mod.evaluate_hook(
                {
                    "invocationNum": 0,
                    "lastUserInput": "/pin conv-other",
                    "conversationId": "conv-cur",
                },
                pins_path=pins_path,
                db_path=db_path,
                sync_fn=lambda cid, val: synced.append((cid, val)) or True,
                nudge_fn=lambda: nudged.append(True),
            )
            self.assertTrue(pins_mod.is_pinned("conv-other-1234", pins_path))
            self.assertIn(
                "conv-oth",
                res4["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"],
            )

    def test_hooks_json_and_skills_frontmatter(self) -> None:
        root = Path(__file__).resolve().parent.parent
        raw_hooks = (root / "agy/hooks.json").read_text(encoding="utf-8")
        self.assertNotIn("/home/", raw_hooks)
        hooks_data = json.loads(raw_hooks)
        self.assertIn("session-bridge", hooks_data)
        self.assertIn("session-pins", hooks_data)
        pre = hooks_data["session-pins"]["PreInvocation"]
        self.assertIsInstance(pre, list)
        self.assertEqual(pre[0]["command"], "~/.gemini/antigravity-cli/pin-hook.py")

        for name in ("pin", "unpin"):
            skill_text = (root / f"agy/skills/{name}/SKILL.md").read_text(encoding="utf-8")
            self.assertIn(f"name: {name}", skill_text)
            self.assertIn("description:", skill_text)
            self.assertIn("disable-model-invocation: true", skill_text)
            self.assertIn(f"<!-- hyperagy:cmd={name} -->", skill_text)


class TestStatuslineSwitcherAndOverlay(unittest.TestCase):
    def test_statusline_pin_indicator(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pins_file = Path(tmp) / "pins.json"
            pins_mod.set_pinned("conv-1", True, pins_file)

            with patch.dict(os.environ, {"HYPERAGY_PINS_FILE": str(pins_file)}):
                self.assertTrue(statusline_mod.is_conversation_pinned("conv-1"))
                self.assertFalse(statusline_mod.is_conversation_pinned("conv-2"))

            titled = statusline_mod.format_left_status(
                "Refactor Auth", "📁 ~/repo", "", 100, pinned=True
            )
            self.assertIn("📌", titled)
            self.assertIn("✦ Refactor Auth", titled)

            untitled = statusline_mod.format_left_status(
                "", "📁 ~/repo", "", 100, pinned=True
            )
            self.assertIn("📌", untitled)
            self.assertIn("📁 ~/repo", untitled)

            unpinned = statusline_mod.format_left_status(
                "Refactor Auth", "📁 ~/repo", "", 100, pinned=False
            )
            self.assertNotIn("📌", unpinned)

    def test_switcher_reads_both_pin_files_and_sorts_pinned_first(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            sessions_dir = tmp_dir / "sessions"
            sessions_dir.mkdir()
            agy_pins = tmp_dir / "agy-pins.json"
            omp_pins = tmp_dir / "omp-pins.json"
            agy_pins.write_text('["agy-pinned-conv"]', encoding="utf-8")
            omp_pins.write_text('["omp-pinned-id"]', encoding="utf-8")

            records = [
                {
                    "pid": os.getpid(),
                    "sessionName": "✦ agy-unpinned-older",
                    "kittyWindowId": 11,
                    "kittySocketPath": "unix:/tmp/k",
                    "kittyPid": 100,
                    "state": "idle",
                    "cwd": "/tmp/a",
                    "updatedAt": "2026-12-18T10:00:00Z",
                    "agyConversationId": "agy-unpinned",
                    "sessionId": "agy-unpi",
                },
                {
                    "pid": os.getpid(),
                    "sessionName": "✦ agy-pinned",
                    "kittyWindowId": 12,
                    "kittySocketPath": "unix:/tmp/k",
                    "kittyPid": 100,
                    "state": "idle",
                    "cwd": "/tmp/b",
                    "updatedAt": "2026-12-18T12:00:00Z",
                    "agyConversationId": "agy-pinned-conv",
                    "sessionId": "agy-pinn",
                },
                {
                    "pid": os.getpid(),
                    "sessionName": "omp-unpinned-waiting",
                    "kittyWindowId": 13,
                    "kittySocketPath": "unix:/tmp/k",
                    "kittyPid": 100,
                    "state": "waiting",
                    "waitingSince": "2026-12-18T12:00:00Z",
                    "cwd": "/tmp/c",
                    "updatedAt": "2026-12-18T12:00:00Z",
                    "sessionId": "omp-other",
                },
                {
                    "pid": os.getpid(),
                    "sessionName": "omp-pinned-idle",
                    "kittyWindowId": 14,
                    "kittySocketPath": "unix:/tmp/k",
                    "kittyPid": 100,
                    "state": "idle",
                    "cwd": "/tmp/d",
                    "updatedAt": "2026-12-18T13:00:00Z",
                    "sessionId": "omp-pinned-id",
                },
            ]
            # Use unique fake PIDs and mock liveness/startTime
            for idx, rec in enumerate(records, start=2001):
                rec["pid"] = idx
                (sessions_dir / f"{idx}.json").write_text(json.dumps(rec), encoding="utf-8")

            with (
                patch.object(switcher_mod, "SESSIONS_DIR", sessions_dir),
                patch.object(switcher_mod, "is_pid_alive", return_value=True),
                patch.object(switcher_mod, "read_start_time", return_value=None),
            ):
                pins = switcher_mod.load_pinned_ids(agy_pins, omp_pins)
                loaded = switcher_mod.load_sessions(999, pinned_ids=pins)

            self.assertEqual(
                [e["sessionName"] for e in loaded],
                [
                    "omp-unpinned-waiting",
                    "✦ agy-pinned",
                    "omp-pinned-idle",
                    "✦ agy-unpinned-older",
                ],
            )
            line_pinned = switcher_mod.format_entry_line(
                1, loaded[1], "/home/user", pinned=True
            )
            self.assertIn("💤 📌 ✦ agy-pinned", line_pinned)

    def test_resume_overlay_exec_load_and_helpers(self) -> None:
        src_path = Path(__file__).resolve().parent.parent / "kitty/resume_overlay.py"
        code = compile(src_path.read_text(encoding="utf-8"), str(src_path), "exec")
        g: dict[str, object] = {"__name__": "kitten"}
        saved = sys.modules.pop("kitten", None)
        try:
            exec(code, g)
        finally:
            if saved is not None:
                sys.modules["kitten"] = saved
        self.assertTrue(callable(g.get("main")))
        self.assertTrue(callable(g.get("handle_result")))

        now = datetime(2026, 12, 18, 17, 15, 0, tzinfo=timezone.utc)
        self.assertEqual(
            resume_mod.format_relative_time("2026-12-18 17:13:06.563028955+00:00", now=now),
            "1m ago",
        )
        self.assertEqual(
            resume_mod.format_relative_time("2026-12-16 17:15:00+00:00", now=now),
            "2d ago",
        )

        items = [
            pins_mod.ConversationSummary(
                id="c1-full",
                title="Pinned Auth Refactor",
                preview="jwt tokens",
                last_modified="2026-12-18 17:00:00+00:00",
                step_count=12,
                workspace_paths=("/home/daap/Codes/proj-a",),
                pinned=True,
            ),
            pins_mod.ConversationSummary(
                id="c2-full",
                title="Recent Bugfix",
                preview="fix crash",
                last_modified="2026-12-18 17:10:00+00:00",
                step_count=5,
                workspace_paths=("/home/daap/Codes/proj-b",),
                pinned=False,
            ),
        ]
        self.assertEqual(len(resume_mod.filter_conversations(items, "auth jwt")), 1)
        rows = resume_mod.build_display_rows(items)
        self.assertEqual(
            [r[0] for r in rows],
            ["header", "item", "header", "item"],
        )
        plain, scroll = resume_mod.render_resume_panel(
            items=items,
            selected_idx=0,
            query="",
            all_workspaces=True,
            current_conv_id="c1-full",
            max_cols=88,
            max_rows=20,
            status_msg="📌 Pinned",
            ansi=False,
            now=now,
        )
        joined = "\n".join(plain)
        self.assertIn("Pinned", joined)
        self.assertIn("Recent", joined)
        self.assertIn("📌 Pinned Auth Refactor current", joined)
        self.assertIn("📌 Pinned", joined)
        self.assertEqual(scroll, 0)

    def test_app_shortcut_agy_pin_and_agy_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            pins_path = tmp_dir / "session-pins.json"
            sessions_dir = tmp_dir / "sessions"
            sessions_dir.mkdir()
            agy_pid = 424242
            (sessions_dir / f"{agy_pid}.json").write_text(
                json.dumps(
                    {
                        "pid": agy_pid,
                        "agyConversationId": "conv-active-99",
                        "state": "idle",
                    }
                ),
                encoding="utf-8",
            )

            class FakeWindow:
                def __init__(self, screen: str) -> None:
                    self.id = 77
                    self.destroyed = False
                    self.screen = screen
                    self.keys: list[str] = []
                    self.child = types.SimpleNamespace(
                        foreground_processes=[
                            {"pid": agy_pid, "cmdline": ["agy"], "cwd": tmp}
                        ]
                    )

                def as_text(self, as_ansi: bool = False) -> str:
                    return self.screen

                def send_key(self, key: str) -> None:
                    self.keys.append(key)

            class FakeBoss:
                def __init__(self) -> None:
                    self.window_id_map: dict[int, object] = {}
                    self.launched: list[tuple[str, ...]] = []
                    self.overlay_calls: list[dict[str, object]] = []

                def launch(self, *args: str) -> None:
                    self.launched.append(args)

                def run_kitten_with_metadata(
                    self,
                    kitten: str,
                    args: list[str],
                    window: object,
                    custom_callback,
                    action_on_removal,
                ):
                    self.overlay_calls.append(
                        {
                            "kitten": kitten,
                            "args": args,
                            "callback": custom_callback,
                            "removal": action_on_removal,
                        }
                    )
                    return types.SimpleNamespace(id=888, destroyed=False)

            prompt_screen = "\n".join(
                [
                    "─" * 40,
                    "> ",
                    "─" * 40,
                    "[default]  ─5%───|───1M─  Gemini 4 Neon (high)",
                ]
            )
            boss = FakeBoss()
            win = FakeWindow(prompt_screen)
            boss.window_id_map[win.id] = win

            nudged_pids: list[int] = []
            with (
                patch.dict(
                    os.environ,
                    {
                        "HYPERAGY_PINS_FILE": str(pins_path),
                        "HYPERAGY_SESSIONS_DIR": str(sessions_dir),
                    },
                ),
                patch.object(
                    pins_mod,
                    "nudge_agy_statusline",
                    side_effect=lambda p: nudged_pids.append(p) or True,
                ),
                patch.object(
                    app_shortcut_mod, "_load_session_pins", return_value=pins_mod
                ),
            ):
                # Toggle pin ON
                app_shortcut_mod._run_agy_pin(boss, win, {"agy"}, "alt+k")
                self.assertTrue(pins_mod.is_pinned("conv-active-99", pins_path))
                self.assertEqual(nudged_pids, [agy_pid])

                # When overlay open (prompt not visible) -> forwards fallback key
                win.screen = "Switch Model\n  Search:\n"
                app_shortcut_mod._run_agy_pin(boss, win, {"agy"}, "alt+k")
                self.assertEqual(win.keys, ["alt+k"])

                # Launch resume overlay & test deduplication
                win.screen = prompt_screen
                app_shortcut_mod._run_agy_resume(boss, win, {"agy"}, "alt+r")
                self.assertEqual(len(boss.overlay_calls), 1)
                self.assertEqual(boss.overlay_calls[0]["kitten"], "resume_overlay.py")
                self.assertEqual(
                    boss.overlay_calls[0]["args"],
                    [tmp, "conv-active-99", str(agy_pid)],
                )

                # Deduplicates while overlay window is alive
                boss.window_id_map[888] = types.SimpleNamespace(id=888, destroyed=False)
                app_shortcut_mod._run_agy_resume(boss, win, {"agy"}, "alt+r")
                self.assertEqual(len(boss.overlay_calls), 1)

                cb = boss.overlay_calls[0]["callback"]
                # No-op when resuming currently active conversation
                with patch.object(app_shortcut_mod, "_run_stash_cmd") as stash_mock:
                    cb({"action": "resume", "conversation_id": "conv-active-99"}, win.id, boss)
                    stash_mock.assert_not_called()

                # Resumes another conversation via /resume <id>
                with (
                    patch.object(
                        app_shortcut_mod, "_matches_foreground_app", return_value=True
                    ),
                    patch.object(app_shortcut_mod, "_run_stash_cmd") as stash_mock,
                ):
                    cb({"action": "resume", "conversation_id": "conv-other-42"}, win.id, boss)
                    stash_mock.assert_called_once_with(
                        boss, win, {"agy"}, "alt+r", "/resume conv-other-42"
                    )

                # Resume in new Kitty tab
                with patch.object(
                    app_shortcut_mod.shutil, "which", return_value="/usr/local/bin/agy"
                ):
                    cb(
                        {
                            "action": "resume_tab",
                            "conversation_id": "conv-tab-77",
                            "cwd": tmp,
                        },
                        win.id,
                        boss,
                    )
                self.assertEqual(len(boss.launched), 1)
                self.assertIn("--resume", boss.launched[0])
                self.assertIn("conv-tab-77", boss.launched[0])


if __name__ == "__main__":
    unittest.main()
