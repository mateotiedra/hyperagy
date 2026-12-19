from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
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
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


wo = _load_module("worktree_overlay", "kitty/worktree_overlay.py")
Worktree = wo.Worktree
WorktreeError = wo.WorktreeError

PORCELAIN = """worktree /workspace/repo
HEAD 0123456789abcdef0123456789abcdef01234567
branch refs/heads/main

worktree /workspace/feature worktree
HEAD abcdefabcdefabcdefabcdefabcdefabcdefabcd
branch refs/heads/feature/cool

worktree /workspace/detached
HEAD fedcba9876543210fedcba9876543210fedcba98
detached
"""

WORKTREES = [
    Worktree(path="/workspace/repo", branch="refs/heads/main"),
    Worktree(path="/workspace/feature worktree", branch="refs/heads/feature/cool"),
    Worktree(path="/workspace/detached", branch=None),
]


def _make_sync_runner(
    *,
    counts: str,
    initial_heads: str = "local remote",
    verified_heads: str = "synced synced",
    status: str = "",
    fail: str | None = None,
):
    calls: list[list[str]] = []
    rev_parse_count = 0

    def run(args):
        nonlocal rev_parse_count
        arg_list = list(args)
        calls.append(arg_list)
        if "fetch" in arg_list:
            op = "fetch"
        elif "rev-list" in arg_list:
            op = "compare"
        elif "rev-parse" in arg_list:
            op = "resolve"
        elif "status" in arg_list:
            op = "status"
        elif "merge" in arg_list:
            op = "merge"
        elif "update-ref" in arg_list:
            op = "update-ref"
        elif "push" in arg_list:
            op = "push"
        else:
            op = "unknown"
        if op == fail:
            raise RuntimeError(f"{op} failed")
        if op == "resolve":
            rev_parse_count += 1
            return initial_heads if rev_parse_count == 1 else verified_heads
        if op == "compare":
            return counts
        if op == "status":
            return status
        return ""

    return calls, run


def _has_mutation(calls: list[list[str]]) -> bool:
    return any(
        "merge" in args or "push" in args or "update-ref" in args for args in calls
    )


class TestWorktreeDiscoveryHelpers(unittest.TestCase):
    def test_parses_paths_with_spaces_branches_and_detached(self) -> None:
        self.assertEqual(wo.parse_worktree_porcelain(PORCELAIN), WORKTREES)

    def test_select_sibling_worktrees_filters_missing_dirs(self) -> None:
        self.assertEqual(
            wo.select_sibling_worktrees(WORKTREES, "/workspace/repo", lambda _p: True),
            WORKTREES,
        )
        self.assertEqual(
            wo.select_sibling_worktrees(
                WORKTREES,
                "/workspace/repo",
                lambda p: p != "/workspace/detached",
            ),
            WORKTREES[:2],
        )

    def test_labels_current_sibling_detached_and_deduplicates(self) -> None:
        self.assertEqual(
            wo.worktree_label(WORKTREES[0], "/workspace/repo"),
            "repo — refs/heads/main (current)",
        )
        self.assertEqual(
            wo.worktree_label(WORKTREES[1]),
            "feature worktree — refs/heads/feature/cool",
        )
        self.assertEqual(wo.worktree_label(WORKTREES[2]), "detached — (detached)")

        self.assertEqual(
            wo.worktree_status_label(WORKTREES[0], "/workspace/repo", True),
            "🔴 Active — repo — refs/heads/main (current)",
        )
        self.assertEqual(
            wo.worktree_status_label(WORKTREES[1], "/workspace/repo", False),
            "🟢 Available — feature worktree — refs/heads/feature/cool",
        )
        self.assertEqual(
            wo.unique_labels(["a", "b", "a", "a"]),
            ["a", "b", "a (2)", "a (3)"],
        )
        self.assertEqual(wo.default_selection_index([True, False, False]), 1)
        self.assertEqual(wo.default_selection_index([True, True]), 0)

    def test_is_worktree_occupied_matches_exact_and_nested_only(self) -> None:
        self.assertTrue(wo.is_worktree_occupied("/workspace/repo", ["/workspace/repo"]))
        self.assertTrue(
            wo.is_worktree_occupied("/workspace/repo", ["/workspace/repo/src/app"])
        )
        self.assertFalse(
            wo.is_worktree_occupied(
                "/workspace/repo", ["/workspace/repository", "/workspace"]
            )
        )

    def test_read_live_session_cwds_filters_dead_zombie_reused_and_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            # Valid live session
            (tmp_dir / "1001.json").write_text(
                json.dumps({"pid": 1001, "startTime": 500, "cwd": "/repo/one"}),
                encoding="utf-8",
            )
            # Reused PID (startTime mismatch)
            (tmp_dir / "1002.json").write_text(
                json.dumps({"pid": 1002, "startTime": 500, "cwd": "/repo/reused"}),
                encoding="utf-8",
            )
            # Zombie process
            (tmp_dir / "1003.json").write_text(
                json.dumps({"pid": 1003, "startTime": 500, "cwd": "/repo/zombie"}),
                encoding="utf-8",
            )
            # Dead process
            (tmp_dir / "1004.json").write_text(
                json.dumps({"pid": 1004, "startTime": 500, "cwd": "/repo/dead"}),
                encoding="utf-8",
            )
            # Invalid JSON & mismatched pid
            (tmp_dir / "1005.json").write_text("{bad json", encoding="utf-8")
            (tmp_dir / "1006.json").write_text(
                json.dumps({"pid": 9999, "cwd": "/repo/mismatch"}), encoding="utf-8"
            )
            (tmp_dir / "not-a-pid.json").write_text("{}", encoding="utf-8")

            def fake_kill(pid: int, _sig: int) -> None:
                if pid == 1004:
                    raise ProcessLookupError()

            def fake_stat(pid: int):
                if pid == 1001:
                    return ("S", 500)
                if pid == 1002:
                    return ("S", 999)
                if pid == 1003:
                    return ("Z", 500)
                return None

            with (
                patch.object(wo.os, "kill", side_effect=fake_kill),
                patch.object(wo, "_read_proc_stat", side_effect=fake_stat),
            ):
                self.assertEqual(wo.read_live_session_cwds(tmp_dir), ["/repo/one"])

    def test_loads_under_kitty_exec_without_sys_modules_entry(self) -> None:
        src_path = Path(__file__).resolve().parent.parent / "kitty/worktree_overlay.py"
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
        wt = g["Worktree"](path="/a", branch="refs/heads/main")
        self.assertEqual((wt.path, wt.branch), ("/a", "refs/heads/main"))


class TestMainSynchronization(unittest.TestCase):
    def test_classifies_histories(self) -> None:
        self.assertEqual(wo.classify_main_sync(0, 0), "equal")
        self.assertEqual(wo.classify_main_sync(0, 2), "local-behind")
        self.assertEqual(wo.classify_main_sync(3, 0), "local-ahead")
        self.assertEqual(wo.classify_main_sync(1, 1), "diverged")

    def test_leaves_equal_refs_unchanged(self) -> None:
        calls, run = _make_sync_runner(
            counts="0 0", initial_heads="same same", verified_heads="same same"
        )
        self.assertEqual(wo.sync_main("/workspace/repo", WORKTREES, run), "same")
        self.assertFalse(_has_mutation(calls))

    def test_fast_forwards_clean_checked_out_main(self) -> None:
        calls, run = _make_sync_runner(counts="0 2", verified_heads="remote remote")
        self.assertEqual(wo.sync_main("/workspace/repo", WORKTREES, run), "remote")
        merge_call = next(c for c in calls if "merge" in c)
        self.assertEqual(
            merge_call,
            ["-C", "/workspace/repo", "merge", "--ff-only", "refs/remotes/origin/main"],
        )

    def test_fast_forwards_non_checked_out_main_with_expected_old_sha(self) -> None:
        calls, run = _make_sync_runner(counts="0 2", verified_heads="remote remote")
        self.assertEqual(wo.sync_main("/workspace/repo", WORKTREES[1:], run), "remote")
        update_call = next(c for c in calls if "update-ref" in c)
        self.assertEqual(
            update_call,
            ["-C", "/workspace/repo", "update-ref", "refs/heads/main", "remote", "local"],
        )

    def test_pushes_ahead_main_without_force(self) -> None:
        calls, run = _make_sync_runner(counts="3 0", verified_heads="local local")
        self.assertEqual(wo.sync_main("/workspace/repo", WORKTREES, run), "local")
        push_call = next(c for c in calls if "push" in c)
        self.assertEqual(
            push_call,
            ["-C", "/workspace/repo", "push", "origin", "refs/heads/main:refs/heads/main"],
        )
        self.assertNotIn("--force", push_call)

    def test_rejects_divergence_without_mutation(self) -> None:
        calls, run = _make_sync_runner(counts="1 1")
        with self.assertRaises(WorktreeError) as ctx:
            wo.sync_main("/workspace/repo", WORKTREES, run)
        self.assertEqual(str(ctx.exception), "Local main and origin/main have diverged.")
        self.assertFalse(_has_mutation(calls))

    def test_rejects_dirty_checked_out_main(self) -> None:
        calls, run = _make_sync_runner(counts="0 1", status=" M file")
        with self.assertRaises(WorktreeError) as ctx:
            wo.sync_main("/workspace/repo", WORKTREES, run)
        self.assertEqual(str(ctx.exception), "Main worktree has uncommitted changes.")
        self.assertFalse(_has_mutation(calls))

    def test_maps_all_failure_modes(self) -> None:
        cases = [
            ({"counts": "0 0", "fail": "fetch"}, WORKTREES, "Could not fetch origin/main."),
            (
                {"counts": "0 0", "fail": "compare"},
                WORKTREES,
                "Could not compare local main with origin/main.",
            ),
            (
                {"counts": "0 1", "fail": "status"},
                WORKTREES,
                "Could not inspect the main worktree.",
            ),
            (
                {"counts": "0 1", "fail": "merge"},
                WORKTREES,
                "Could not fast-forward local main.",
            ),
            (
                {"counts": "0 1", "fail": "update-ref"},
                WORKTREES[1:],
                "Could not fast-forward local main.",
            ),
            (
                {"counts": "1 0", "fail": "push"},
                WORKTREES,
                "Could not push local main to origin/main.",
            ),
        ]
        for opts, trees, expected_msg in cases:
            _, run = _make_sync_runner(**opts)
            with self.assertRaises(WorktreeError) as ctx:
                wo.sync_main("/workspace/repo", trees, run)
            self.assertEqual(str(ctx.exception), expected_msg)

    def test_rejects_final_sha_mismatch(self) -> None:
        _, run = _make_sync_runner(
            counts="0 0", initial_heads="same same", verified_heads="local remote"
        )
        with self.assertRaises(WorktreeError) as ctx:
            wo.sync_main("/workspace/repo", WORKTREES, run)
        self.assertEqual(
            str(ctx.exception), "Main synchronization could not be verified."
        )


class TestLiteralArgsAndExecution(unittest.TestCase):
    def test_literal_create_branch_and_kitty_launch_args(self) -> None:
        target = "/workspace/feature worktree; touch SHOULD-NOT-RUN $(id)"
        branch = "feature/new-worktree"
        main_head = "abcdefabcdefabcdefabcdefabcdefabcdefabcd"
        path_env = "/home/daap/.local/bin:/usr/bin"

        self.assertEqual(
            wo.build_create_branch_args(target, branch, main_head),
            ["-C", target, "switch", "-c", branch, main_head],
        )

        launch_args = wo.build_kitty_launch_args(
            target, path_env, "/home/daap/.local/bin/agy", source_window_id=42
        )
        self.assertEqual(
            launch_args,
            [
                "--type=tab",
                "--source-window=id:42",
                f"--cwd={target}",
                f"--env=PATH={path_env}",
                "--",
                "/home/daap/.local/bin/agy",
            ],
        )
        self.assertNotIn("sh", launch_args)
        self.assertNotIn("-c", launch_args)

    def test_execute_worktree_switch_validation_and_payloads(self) -> None:
        with self.assertRaises(WorktreeError) as ctx:
            wo.execute_worktree_switch(
                "/workspace/repo",
                WORKTREES,
                WORKTREES[1],
                "   ",
                "/usr/bin",
                run=lambda _a: "",
            )
        self.assertEqual(str(ctx.exception), "Branch name cannot be empty.")

        # Dirty target worktree rejected
        def dirty_run(args):
            if "status" in args:
                return " M dirty.py\n"
            return ""

        with self.assertRaises(WorktreeError) as ctx:
            wo.execute_worktree_switch(
                "/workspace/repo",
                WORKTREES,
                WORKTREES[1],
                "feature/x",
                "/usr/bin",
                run=dirty_run,
            )
        self.assertEqual(
            str(ctx.exception), "Selected worktree has uncommitted changes."
        )

        # Missing PATH / missing agy binary on sibling target
        with self.assertRaises(WorktreeError) as ctx:
            wo.execute_worktree_switch(
                "/workspace/repo",
                WORKTREES,
                WORKTREES[1],
                "feature/x",
                "",
                run=lambda _a: "",
            )
        self.assertEqual(str(ctx.exception), "PATH is unavailable; cannot start agy.")

        with self.assertRaises(WorktreeError) as ctx:
            wo.execute_worktree_switch(
                "/workspace/repo",
                WORKTREES,
                WORKTREES[1],
                "feature/x",
                "/usr/bin",
                run=lambda _a: "",
                which=lambda _cmd, path=None: None,
            )
        self.assertEqual(str(ctx.exception), "agy binary not found in PATH.")

        # Switched in current worktree (does not require PATH/agy)
        _, sync_ok_run = _make_sync_runner(
            counts="0 0", initial_heads="aaa aaa", verified_heads="aaa aaa"
        )
        res_current = wo.execute_worktree_switch(
            "/workspace/repo",
            WORKTREES,
            WORKTREES[0],
            "feature/in-place",
            "",
            run=sync_ok_run,
        )
        self.assertEqual(
            res_current,
            {
                "action": "switched",
                "cwd": "/workspace/repo",
                "branch": "feature/in-place",
            },
        )

        # Launch in sibling worktree
        _, sync_ok_run2 = _make_sync_runner(
            counts="0 0", initial_heads="bbb bbb", verified_heads="bbb bbb"
        )
        res_sibling = wo.execute_worktree_switch(
            "/workspace/repo",
            WORKTREES,
            WORKTREES[1],
            "feature/sibling",
            "/custom/bin:/usr/bin",
            run=sync_ok_run2,
            which=lambda _cmd, path=None: "/custom/bin/agy",
        )
        self.assertEqual(
            res_sibling,
            {
                "action": "launch",
                "cwd": "/workspace/feature worktree",
                "branch": "feature/sibling",
                "path_env": "/custom/bin:/usr/bin",
                "agy_bin": "/custom/bin/agy",
            },
        )

    def test_base_options_and_branch_filtering(self) -> None:
        self.assertEqual(
            wo.build_base_options(Worktree("/repo/wt-1", "refs/heads/feat/a")),
            [
                wo.BaseOption("current", "Current branch (feat/a)", "refs/heads/feat/a"),
                wo.BaseOption("main", "main — sync with origin/main", "refs/heads/main"),
                wo.BaseOption("other", "Other branch...", ""),
            ],
        )
        self.assertEqual(
            wo.build_base_options(Worktree("/repo/main", "refs/heads/main")),
            [
                wo.BaseOption(
                    "main",
                    "Current branch (main) — sync with origin/main",
                    "refs/heads/main",
                ),
                wo.BaseOption("other", "Other branch...", ""),
            ],
        )
        self.assertEqual(
            wo.build_base_options(Worktree("/repo/detached", None), "abc1234"),
            [
                wo.BaseOption("current", "Current HEAD (abc1234)", "HEAD"),
                wo.BaseOption("main", "main — sync with origin/main", "refs/heads/main"),
                wo.BaseOption("other", "Other branch...", ""),
            ],
        )

        def branch_run(args):
            if "for-each-ref" in args:
                return "\n".join(
                    [
                        "feat/a",
                        "main",
                        "origin",
                        "origin/HEAD",
                        "origin/main",
                        "feat/a",
                        "origin/feat/b",
                    ]
                )
            raise AssertionError(f"Unexpected args: {args}")

        branches = wo.list_available_branches("/repo", run=branch_run)
        self.assertEqual(branches, ["feat/a", "main", "origin/main", "origin/feat/b"])
        self.assertEqual(wo.filter_branches(branches, ""), branches)
        self.assertEqual(wo.filter_branches(branches, "feat b"), ["origin/feat/b"])
        self.assertEqual(wo.filter_branches(branches, "FEAT"), ["feat/a", "origin/feat/b"])

    def test_resolve_base_commit_and_local_switch(self) -> None:
        calls: list[list[str]] = []

        def local_run(args):
            arg_list = list(args)
            calls.append(arg_list)
            if "status" in arg_list:
                return ""
            if "rev-parse" in arg_list:
                return "deadbeef1234\n"
            return ""

        sha = wo.resolve_base_commit("/workspace/repo", "refs/heads/feature/cool", run=local_run)
        self.assertEqual(sha, "deadbeef1234")

        def failing_run(_args):
            raise RuntimeError("missing ref")

        with self.assertRaisesRegex(WorktreeError, "Could not resolve base branch: feat/missing"):
            wo.resolve_base_commit("/workspace/repo", "refs/heads/feat/missing", run=failing_run)

        calls.clear()
        res = wo.execute_worktree_switch(
            "/workspace/repo",
            WORKTREES,
            WORKTREES[1],
            "feature/from-cool",
            "/custom/bin:/usr/bin",
            base_ref="refs/heads/feature/cool",
            sync_base=False,
            run=local_run,
            which=lambda _cmd, path=None: "/custom/bin/agy",
        )
        self.assertEqual(res["action"], "launch")
        self.assertFalse(
            any(
                op in arg
                for arg in calls
                for op in ("fetch", "push", "merge", "update-ref")
            )
        )
        self.assertIn(
            ["-C", "/workspace/feature worktree", "switch", "-c", "feature/from-cool", "deadbeef1234"],
            calls,
        )


class TestRealGitIntegration(unittest.TestCase):
    def test_end_to_end_behind_main_sync_and_sibling_branch_creation(self) -> None:
        git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test User",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test User",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }

        def git(*args: str) -> str:
            proc = subprocess.run(
                ["git", *args],
                env=git_env,
                capture_output=True,
                text=True,
                check=True,
            )
            return proc.stdout.strip()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin_bare = root / "origin.git"
            repo_main = root / "repo-main"
            repo_sibling = root / "repo-1"
            helper_clone = root / "helper"

            git("init", "--bare", "--initial-branch=main", str(origin_bare))
            git("clone", str(origin_bare), str(repo_main))
            (repo_main / "README.md").write_text("init\n", encoding="utf-8")
            git("-C", str(repo_main), "add", "README.md")
            git("-C", str(repo_main), "commit", "-m", "initial")
            git("-C", str(repo_main), "push", "-u", "origin", "main")

            # Create a sibling worktree on a side branch
            git("-C", str(repo_main), "worktree", "add", "-b", "side-old", str(repo_sibling))

            # Advance origin/main from a separate clone so repo_main's local main is behind
            git("clone", str(origin_bare), str(helper_clone))
            (helper_clone / "README.md").write_text("init\nadvanced\n", encoding="utf-8")
            git("-C", str(helper_clone), "add", "README.md")
            git("-C", str(helper_clone), "commit", "-m", "advance main")
            git("-C", str(helper_clone), "push", "origin", "main")
            expected_head = git("-C", str(helper_clone), "rev-parse", "HEAD")

            # Discover worktrees from repo_main with no external session files
            empty_sessions = root / "sessions"
            current_path, worktrees, occupied, labels = wo.discover_worktrees(
                str(repo_main), sessions_dir=empty_sessions
            )
            self.assertEqual(os.path.realpath(current_path), os.path.realpath(repo_main))
            self.assertEqual(len(worktrees), 2)
            self.assertEqual(occupied, [True, False])
            self.assertEqual(wo.default_selection_index(occupied), 1)
            self.assertTrue(labels[0].startswith("🔴 Active — repo-main — refs/heads/main (current)"))
            self.assertTrue(labels[1].startswith("🟢 Available — repo-1 — refs/heads/side-old"))

            # Execute switch on sibling worktree
            target = worktrees[1]
            res = wo.execute_worktree_switch(
                current_path,
                worktrees,
                target,
                "feature/agy-smoke",
                "/usr/local/bin:/usr/bin",
                which=lambda _cmd, path=None: "/usr/local/bin/agy",
            )
            self.assertEqual(
                res,
                {
                    "action": "launch",
                    "cwd": target.path,
                    "branch": "feature/agy-smoke",
                    "path_env": "/usr/local/bin:/usr/bin",
                    "agy_bin": "/usr/local/bin/agy",
                },
            )

            self.assertEqual(
                git("-C", target.path, "rev-parse", "--abbrev-ref", "HEAD"),
                "feature/agy-smoke",
            )
            self.assertEqual(git("-C", target.path, "rev-parse", "HEAD"), expected_head)
            self.assertEqual(
                git("-C", str(repo_main), "rev-parse", "refs/heads/main"),
                expected_head,
            )
            self.assertEqual(
                git("-C", str(repo_main), "rev-parse", "refs/remotes/origin/main"),
                expected_head,
            )

    def test_end_to_end_branch_from_current_non_main_branch(self) -> None:
        git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test User",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test User",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }

        def git(*args: str) -> str:
            proc = subprocess.run(
                ["git", *args],
                env=git_env,
                capture_output=True,
                text=True,
                check=True,
            )
            return proc.stdout.strip()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_main = root / "repo-main"
            repo_sibling = root / "repo-1"

            git("init", "--initial-branch=main", str(repo_main))
            (repo_main / "README.md").write_text("main\n", encoding="utf-8")
            git("-C", str(repo_main), "add", "README.md")
            git("-C", str(repo_main), "commit", "-m", "main initial")
            main_sha = git("-C", str(repo_main), "rev-parse", "HEAD")

            git("-C", str(repo_main), "switch", "-c", "feat/current")
            (repo_main / "feat.txt").write_text("feat\n", encoding="utf-8")
            git("-C", str(repo_main), "add", "feat.txt")
            git("-C", str(repo_main), "commit", "-m", "feat commit")
            feat_sha = git("-C", str(repo_main), "rev-parse", "HEAD")
            self.assertNotEqual(feat_sha, main_sha)

            git("-C", str(repo_main), "worktree", "add", "-b", "side-old", str(repo_sibling))

            current_path, worktrees, _occ, _labels = wo.discover_worktrees(
                str(repo_main), sessions_dir=root / "sessions"
            )
            target = next(
                wt
                for wt in worktrees
                if os.path.realpath(wt.path) == os.path.realpath(repo_sibling)
            )
            res = wo.execute_worktree_switch(
                current_path,
                worktrees,
                target,
                "feat/stacked",
                "/usr/local/bin:/usr/bin",
                base_ref="refs/heads/feat/current",
                sync_base=False,
                which=lambda _cmd, path=None: "/usr/local/bin/agy",
            )
            self.assertEqual(res["action"], "launch")
            self.assertEqual(
                git("-C", target.path, "rev-parse", "--abbrev-ref", "HEAD"),
                "feat/stacked",
            )
            self.assertEqual(git("-C", target.path, "rev-parse", "HEAD"), feat_sha)


class TestWorktreeOverlayRendering(unittest.TestCase):
    def test_visible_len_and_truncate_display_handle_wide_emojis(self) -> None:
        sample = "🔴 Active — very-long-worktree-name"
        self.assertEqual(wo.visible_len("🔴"), 2)
        self.assertEqual(wo.visible_len("🟢"), 2)
        truncated = wo.truncate_display(sample, 16)
        self.assertLessEqual(wo.visible_len(truncated), 16)
        self.assertTrue(truncated.endswith("…"))

    def test_render_worktree_panel_phases(self) -> None:
        labels = [
            "🔴 Active — repo-main — refs/heads/main (current)",
            "🟢 Available — repo-1 — refs/heads/side",
        ]
        select_plain = wo.render_worktree_panel(
            phase="select", labels=labels, selected_idx=1, max_cols=70, ansi=False
        )
        self.assertEqual(select_plain[0], "Open agy in worktree")
        self.assertIn("▸ 🟢 Available — repo-1 — refs/heads/side", select_plain)
        self.assertIn("  🔴 Active — repo-main — refs/heads/main (current)", select_plain)

        base_plain = wo.render_worktree_panel(
            phase="base",
            labels=labels,
            selected_idx=1,
            base_options=["Current branch (feat/a)", "main — sync with origin/main", "Other branch..."],
            base_selected_idx=0,
            max_cols=70,
            ansi=False,
        )
        self.assertEqual(base_plain[0], "Choose base branch")
        self.assertIn("Target: 🟢 Available — repo-1 — refs/heads/side", base_plain)
        self.assertIn("▸ Current branch (feat/a)", base_plain)

        other_plain = wo.render_worktree_panel(
            phase="other_branch",
            labels=labels,
            selected_idx=1,
            other_branches=["feat/a", "origin/feat/b"],
            other_selected_idx=1,
            other_query="feat",
            other_cursor_pos=4,
            max_cols=70,
            max_rows=20,
            ansi=False,
        )
        self.assertEqual(other_plain[0], "Select base branch")
        self.assertIn("Filter ❯ feat[ ]", other_plain)
        self.assertIn("▸ origin/feat/b", other_plain)

        input_plain = wo.render_worktree_panel(
            phase="input",
            labels=labels,
            selected_idx=1,
            base_label="Current branch (feat/a)",
            branch_text="feat/test",
            cursor_pos=4,
            inline_error="Invalid branch name: feat/test",
            max_cols=70,
            ansi=False,
        )
        self.assertIn("Base: Current branch (feat/a)", input_plain)
        self.assertIn("Branch ❯ feat[/]test", input_plain)
        self.assertIn("Invalid branch name: feat/test", input_plain)

        msg_styled = wo.render_worktree_panel(
            phase="message",
            labels=labels,
            selected_idx=0,
            message_text="Could not fetch origin/main.",
            message_kind="error",
            ansi=True,
        )
        self.assertIn("\033[", msg_styled[0])
        self.assertEqual(wo._ANSI_RE.sub("", msg_styled[0]), "Could not fetch origin/main.")


if __name__ == "__main__":
    unittest.main()
