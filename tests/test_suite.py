#!/usr/bin/env python3
"""Zero-dependency regression test suite covering B1-B6, P1 fixes, policy gates, and cli-worker isolation."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
FAKE_CLI_DIR = PLUGIN_ROOT / "tests" / "fake_cli"
COUNCIL_SCRIPT = PLUGIN_ROOT / "scripts" / "council.py"
WORKER_SCRIPT = PLUGIN_ROOT / "scripts" / "worker.py"

if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from core.adapters import ClaudeReducer, ReadOnlyRequest, build_claude_argv, build_codex_argv  # noqa: E402
from core.policy import READ_ONLY, assert_readonly_argv  # noqa: E402


class DesignCouncilRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="dc-test.")
        self.tmp_path = Path(self.tmp.name)
        self.repo_dir = self.tmp_path / "repo"
        self.repo_dir.mkdir()
        (self.repo_dir / "app.py").write_text("print('hello')\n", encoding="utf-8")
        self.state_home = self.tmp_path / "state"
        self.state_home.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = os.environ.copy()
        env["PATH"] = f"{FAKE_CLI_DIR}:{env.get('PATH', '')}"
        env["XDG_STATE_HOME"] = str(self.state_home)
        env["DESIGN_COUNCIL_POLL_S"] = "0.1"
        if extra:
            env.update(extra)
        return env

    def _run_py(
        self,
        script: Path,
        args: list[str],
        extra_env: dict[str, str] | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        res = subprocess.run(
            [sys.executable, str(script), *args],
            capture_output=True,
            text=True,
            env=self._env(extra_env),
            timeout=20,
            check=False,
        )
        if check and res.returncode != 0:
            self.fail(f"Command failed ({res.returncode}): {args}\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
        return res

    def _init_council(self) -> Path:
        res = self._run_py(COUNCIL_SCRIPT, ["init", "--cwd", str(self.repo_dir)])
        run_dir = Path(json.loads(res.stdout)["run_dir"])
        (run_dir / "brief.md").write_text("# Brief\nEvaluate repo/app.py\n", encoding="utf-8")
        (run_dir / "lead_r1.md").write_text("# Lead\nKeep it simple.\n", encoding="utf-8")
        return run_dir

    def test_01_policy_exit_gate(self) -> None:
        assert_readonly_argv(
            "claude",
            ["claude", "-p", "--tools", "Read,Glob,Grep", "--strict-mcp-config", "--setting-sources", "user"],
            READ_ONLY,
        )
        with self.assertRaises(ValueError):
            assert_readonly_argv(
                "claude",
                ["claude", "-p", "--tools", "Read,Write", "--strict-mcp-config", "--setting-sources", "user"],
            )
        with self.assertRaises(ValueError):
            assert_readonly_argv(
                "claude",
                ["claude", "-p", "--tools", "Read", "--permission-mode", "plan", "--strict-mcp-config", "--setting-sources", "user"],
            )
        with self.assertRaises(ValueError):
            assert_readonly_argv("gpt", ["codex", "exec", "--sandbox", "workspace-write", "-c", "mcp_servers={}", "-c", 'approval_policy="never"'])
        with self.assertRaises(ValueError):
            assert_readonly_argv(
                "claude",
                ["claude", "-p", "--tools", "Read,WebFetch", "--strict-mcp-config", "--setting-sources", "user"],
            )
        with self.assertRaises(ValueError):
            assert_readonly_argv(
                "claude",
                ["claude", "-p", "--tools", "Read", "--permission-mode=plan", "--strict-mcp-config", "--setting-sources", "user"],
            )
        with self.assertRaises(ValueError):
            assert_readonly_argv(
                "gpt",
                ["codex", "exec", "--sandbox=workspace-write", "-c", "mcp_servers={}", "-c", 'approval_policy="never"'],
            )
        with self.assertRaises(ValueError):
            assert_readonly_argv("gpt", ["codex", "exec", "--sandbox", "read-only", "-c", 'approval_policy="never"'])

        # Fallback equal to model must be filtered out; Codex effort must be TOML-quoted
        req_c = ReadOnlyRequest(
            seat="claude",
            round_tag="r1",
            prompt_text="hi",
            cwd=self.repo_dir,
            run_dir=self.tmp_path,
            model="sonnet",
            fallback="sonnet",
        )
        argv_c = build_claude_argv(req_c, READ_ONLY)
        self.assertNotIn("--fallback-model", argv_c)

        req_c2 = ReadOnlyRequest(
            seat="claude",
            round_tag="r1",
            prompt_text="hi",
            cwd=self.repo_dir,
            run_dir=self.tmp_path,
            model="sonnet",
            fallback="sonnet,opus",
        )
        argv_c2 = build_claude_argv(req_c2, READ_ONLY)
        self.assertEqual(argv_c2[argv_c2.index("--fallback-model") + 1], "opus")

        req_g = ReadOnlyRequest(
            seat="gpt",
            round_tag="r1",
            prompt_text="hi",
            cwd=self.repo_dir,
            run_dir=self.tmp_path,
            model="gpt-6.3-astra",
            effort="high",
        )
        argv_g = build_codex_argv(req_g, self.tmp_path / "p.md", READ_ONLY)
        self.assertIn('model_reasoning_effort="high"', argv_g)

        # ClaudeReducer deduplicates repeated tool_use snapshots by id
        red = ClaudeReducer()
        ev = {
            "type": "assistant",
            "session_id": "s1",
            "message": {"content": [{"type": "tool_use", "id": "tu-1", "name": "Read"}]},
        }
        red.feed(ev, 1.0, "t1")
        red.feed(ev, 2.0, "t2")
        self.assertEqual(red.tool_calls, 1)

    def test_02_b1_only_rerun_preserves_other_seat(self) -> None:
        run_dir = self._init_council()
        r1 = json.loads(self._run_py(COUNCIL_SCRIPT, ["run", "--run-dir", str(run_dir)]).stdout)
        self.assertEqual(r1["results"]["claude"]["status"], "ok")
        self.assertEqual(r1["results"]["gpt"]["status"], "ok")
        # Re-run only gpt -> claude ok result must remain intact!
        r1_retry = json.loads(self._run_py(COUNCIL_SCRIPT, ["run", "--run-dir", str(run_dir), "--only", "gpt"]).stdout)
        self.assertEqual(r1_retry["results"]["claude"]["status"], "ok")
        self.assertEqual(r1_retry["results"]["gpt"]["status"], "ok")
        # Also verify Codex tool count whitelist excluded todo_list (only command_execution counted = 1)
        self.assertEqual(r1_retry["results"]["gpt"]["tool_calls"], 1)

    def test_03_b2_codex_reconnect_ok_and_missing_terminal_fails(self) -> None:
        run_dir = self._init_council()
        out = json.loads(
            self._run_py(
                COUNCIL_SCRIPT,
                ["run", "--run-dir", str(run_dir), "--only", "gpt"],
                extra_env={"FAKE_CODEX_MODE": "reconnect_then_ok"},
            ).stdout
        )
        gpt = out["results"]["gpt"]
        self.assertEqual(gpt["status"], "ok")
        self.assertTrue(gpt["terminal_verified"])
        self.assertIn("Reconnecting... 1/5", gpt["warnings"])
        self.assertTrue(Path(gpt["output_file"]).exists())

        run_dir2 = self._init_council()
        out2 = json.loads(
            self._run_py(
                COUNCIL_SCRIPT,
                ["run", "--run-dir", str(run_dir2), "--only", "gpt"],
                extra_env={"FAKE_CODEX_MODE": "missing_terminal"},
            ).stdout
        )
        gpt2 = out2["results"]["gpt"]
        self.assertEqual(gpt2["status"], "failed")
        self.assertFalse(gpt2["terminal_verified"])
        self.assertEqual(gpt2["output_file"], "")
        self.assertFalse((run_dir2 / "gpt_r1.md").exists())

    def test_04_b3_branch_missing_duplicate_and_lineage(self) -> None:
        run_dir = self._init_council()
        self._run_py(COUNCIL_SCRIPT, ["run", "--run-dir", str(run_dir)])

        # Missing branch must FAIL, never fall back to main
        bad = self._run_py(
            COUNCIL_SCRIPT,
            ["followup", "--run-dir", str(run_dir), "--target", "both", "--branch", "nonexistent", "--prompt", "hi"],
            check=False,
        )
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("does not exist", bad.stderr)

        # Fork with name 'main' must FAIL
        bad_main = self._run_py(
            COUNCIL_SCRIPT,
            ["followup", "--run-dir", str(run_dir), "--target", "both", "--fork", "--branch-name", "main", "--prompt", "hi"],
            check=False,
        )
        self.assertNotEqual(bad_main.returncode, 0)

        # Valid fork creates named branch with parent='main'
        self._run_py(
            COUNCIL_SCRIPT,
            ["followup", "--run-dir", str(run_dir), "--target", "both", "--fork", "--branch-name", "exp-sql", "--prompt", "try sqlite"],
        )
        # Duplicate fork branch name must FAIL
        dup = self._run_py(
            COUNCIL_SCRIPT,
            ["followup", "--run-dir", str(run_dir), "--target", "both", "--fork", "--branch-name", "exp-sql", "--prompt", "dup"],
            check=False,
        )
        self.assertNotEqual(dup.returncode, 0)
        self.assertIn("already exists", dup.stderr)

        # Normal resume on 'exp-sql' must preserve parent=='main'
        self._run_py(
            COUNCIL_SCRIPT,
            ["followup", "--run-dir", str(run_dir), "--target", "claude", "--branch", "exp-sql", "--prompt", "more details"],
        )
        state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["sessions"]["claude"]["branches"]["exp-sql"]["parent"], "main")
        self.assertEqual(state["sessions"]["claude"]["branches"]["exp-sql"]["head_id"], "claude-sid-fork-1")

    def test_05_b4_failed_r1_seat_excluded_from_debate(self) -> None:
        run_dir = self._init_council()
        self._run_py(
            COUNCIL_SCRIPT,
            ["run", "--run-dir", str(run_dir)],
            extra_env={"FAKE_CLAUDE_MODE": "ok", "FAKE_CODEX_MODE": "fail_with_tid"},
        )
        r2 = json.loads(self._run_py(COUNCIL_SCRIPT, ["debate", "--run-dir", str(run_dir)]).stdout)
        self.assertIn("claude", r2["results"])
        self.assertNotIn("gpt", r2["results"])
        self.assertEqual(r2["results"]["claude"]["status"], "ok")

    def test_06_b5_concurrent_branch_busy_and_sigterm_recovery(self) -> None:
        run_dir = self._init_council()
        self._run_py(COUNCIL_SCRIPT, ["run", "--run-dir", str(run_dir)])

        # Launch slow followup on main
        p1 = subprocess.Popen(
            [sys.executable, str(COUNCIL_SCRIPT), "followup", "--run-dir", str(run_dir), "--target", "claude", "--prompt", "slow"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=self._env({"FAKE_CLAUDE_MODE": "slow_hang"}),
        )
        try:
            time.sleep(0.5)
            # Second concurrent non-fork followup on main must be rejected!
            p2 = self._run_py(
                COUNCIL_SCRIPT,
                ["followup", "--run-dir", str(run_dir), "--target", "claude", "--prompt", "clash"],
                check=False,
            )
            self.assertNotEqual(p2.returncode, 0)
            self.assertIn("currently busy", p2.stderr)

            # Send SIGTERM to p1 -> must exit cleanly and mark round interrupted
            p1.send_signal(signal.SIGTERM)
            p1.wait(timeout=10)
        finally:
            if p1.poll() is None:
                p1.kill()
                p1.wait(timeout=5)
            if p1.stdout:
                p1.stdout.close()
            if p1.stderr:
                p1.stderr.close()

        state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["rounds"]["f1"]["status"], "interrupted")

        # Simulate stale dead PID left in running -> status must auto-reclaim to stale_interrupted
        state["rounds"]["f1"]["status"] = "running"
        state["rounds"]["f1"]["pid"] = 99999999
        (run_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")
        st = json.loads(self._run_py(COUNCIL_SCRIPT, ["status", "--run-dir", str(run_dir)]).stdout)
        self.assertEqual(st["state"]["rounds"]["f1"]["status"], "stale_interrupted")

    def test_07_b6_wrapup_default_off_and_optin_with_activity_guard(self) -> None:
        # Default (no --wrapup): hard timeout stops cleanly with status=timeout
        run_dir = self._init_council()
        out_no = json.loads(
            self._run_py(
                COUNCIL_SCRIPT,
                ["run", "--run-dir", str(run_dir), "--only", "claude", "--hard-timeout", "1"],
                extra_env={"FAKE_CLAUDE_MODE": "hang_then_wrapup"},
            ).stdout
        )
        self.assertEqual(out_no["results"]["claude"]["status"], "timeout")
        self.assertFalse(out_no["results"]["claude"]["wrapped_up"])

        # Opt-in --wrapup with turn activity -> rescues conclusion and records both attempts
        run_dir2 = self._init_council()
        out_yes = json.loads(
            self._run_py(
                COUNCIL_SCRIPT,
                ["run", "--run-dir", str(run_dir2), "--only", "claude", "--hard-timeout", "1", "--wrapup"],
                extra_env={"FAKE_CLAUDE_MODE": "hang_then_wrapup"},
            ).stdout
        )
        c = out_yes["results"]["claude"]
        self.assertEqual(c["status"], "ok")
        self.assertTrue(c["wrapped_up"])
        self.assertEqual(len(c["attempts"]), 2)
        self.assertIn("Wrapped up Claude conclusion", Path(c["output_file"]).read_text(encoding="utf-8"))

        # Followup hanging BEFORE turn activity must NOT trigger wrapup even with --wrapup!
        fu = json.loads(
            self._run_py(
                COUNCIL_SCRIPT,
                ["followup", "--run-dir", str(run_dir2), "--target", "claude", "--hard-timeout", "1", "--wrapup", "--prompt", "q"],
                extra_env={"FAKE_CLAUDE_MODE": "no_activity_hang"},
            ).stdout
        )
        self.assertEqual(fu["results"]["claude"]["status"], "timeout")
        self.assertFalse(fu["results"]["claude"]["wrapped_up"])

    def test_08_init_guards_against_repo_or_nonempty_dir(self) -> None:
        r_same = self._run_py(COUNCIL_SCRIPT, ["init", "--cwd", str(self.repo_dir), "--run-dir", str(self.repo_dir)], check=False)
        self.assertNotEqual(r_same.returncode, 0)
        nonempty = self.tmp_path / "nonempty"
        nonempty.mkdir()
        (nonempty / "keep.txt").write_text("x", encoding="utf-8")
        r_ne = self._run_py(COUNCIL_SCRIPT, ["init", "--cwd", str(self.repo_dir), "--run-dir", str(nonempty)], check=False)
        self.assertNotEqual(r_ne.returncode, 0)

    def test_09_worker_lifecycle_and_cross_skill_isolation(self) -> None:
        # 1. Fresh worker run -> resume -> fork
        w1 = json.loads(
            self._run_py(
                WORKER_SCRIPT,
                ["run", "--seat", "claude", "--cwd", str(self.repo_dir), "--prompt", "Explain app.py"],
            ).stdout
        )
        wdir = Path(w1["run_dir"])
        self.assertEqual(w1["result"]["status"], "ok")

        w2 = json.loads(
            self._run_py(
                WORKER_SCRIPT,
                ["resume", "--run-dir", str(wdir), "--prompt", "Check edge cases"],
            ).stdout
        )
        self.assertEqual(w2["result"]["status"], "ok")

        w3 = json.loads(
            self._run_py(
                WORKER_SCRIPT,
                ["resume", "--run-dir", str(wdir), "--fork", "--branch-name", "alt-design", "--prompt", "Try alt"],
            ).stdout
        )
        self.assertEqual(w3["result"]["status"], "ok")
        self.assertEqual(w3["branch"], "alt-design")

        # 2. Seat mismatch must FAIL
        bad_seat = self._run_py(
            WORKER_SCRIPT,
            ["resume", "--run-dir", str(wdir), "--seat", "gpt", "--prompt", "wrong seat"],
            check=False,
        )
        self.assertNotEqual(bad_seat.returncode, 0)
        self.assertIn("Seat mismatch", bad_seat.stderr)

        # 3. Cross-repo resume must FAIL
        other_repo = self.tmp_path / "other_repo"
        other_repo.mkdir()
        bad_repo = self._run_py(
            WORKER_SCRIPT,
            ["resume", "--run-dir", str(wdir), "--cwd", str(other_repo), "--prompt", "wrong repo"],
            check=False,
        )
        self.assertNotEqual(bad_repo.returncode, 0)
        self.assertIn("Cross-repo resume forbidden", bad_repo.stderr)

        # 4. Cross-skill resume (worker trying to resume council dir, and vice versa) must FAIL
        cdir = self._init_council()
        self._run_py(COUNCIL_SCRIPT, ["run", "--run-dir", str(cdir)])
        cross1 = self._run_py(
            WORKER_SCRIPT,
            ["resume", "--run-dir", str(cdir), "--prompt", "hijack council"],
            check=False,
        )
        self.assertNotEqual(cross1.returncode, 0)
        self.assertIn("Cross-skill resume forbidden", cross1.stderr)

        cross2 = self._run_py(
            COUNCIL_SCRIPT,
            ["followup", "--run-dir", str(wdir), "--target", "claude", "--prompt", "hijack worker"],
            check=False,
        )
        self.assertNotEqual(cross2.returncode, 0)
        self.assertIn("Cross-skill resume forbidden", cross2.stderr)

    def test_10_brief_change_guard_unverified_followup_and_worker_sigterm(self) -> None:
        # 1. Changing brief.md between --only claude and --only gpt must be rejected unless --allow-brief-change
        run_dir = self._init_council()
        self._run_py(COUNCIL_SCRIPT, ["run", "--run-dir", str(run_dir), "--only", "claude"])
        (run_dir / "brief.md").write_text("# Brief\nChanged question!\n", encoding="utf-8")

        blocked = self._run_py(
            COUNCIL_SCRIPT,
            ["run", "--run-dir", str(run_dir), "--only", "gpt"],
            check=False,
        )
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("brief.md changed", blocked.stderr)

        allowed = json.loads(
            self._run_py(
                COUNCIL_SCRIPT,
                ["run", "--run-dir", str(run_dir), "--only", "gpt", "--allow-brief-change"],
            ).stdout
        )
        self.assertTrue(allowed["brief_r1_tampered"])

        # 2. council followup must reject unverified failed branch unless --allow-unverified
        run_dir2 = self._init_council()
        self._run_py(
            COUNCIL_SCRIPT,
            ["run", "--run-dir", str(run_dir2), "--only", "gpt"],
            extra_env={"FAKE_CODEX_MODE": "fail_with_tid"},
        )
        fu_blocked = self._run_py(
            COUNCIL_SCRIPT,
            ["followup", "--run-dir", str(run_dir2), "--target", "gpt", "--prompt", "hi"],
            check=False,
        )
        self.assertNotEqual(fu_blocked.returncode, 0)
        self.assertIn("no verified successful turn", fu_blocked.stderr)

        fu_ok = json.loads(
            self._run_py(
                COUNCIL_SCRIPT,
                ["followup", "--run-dir", str(run_dir2), "--target", "gpt", "--allow-unverified", "--prompt", "hi"],
            ).stdout
        )
        self.assertEqual(fu_ok["results"]["gpt"]["status"], "ok")

        # 3. Main-thread worker.py receiving SIGTERM exits cleanly without lock deadlock and marks interrupted
        wdir = self.tmp_path / "worker-sigterm"
        pw = subprocess.Popen(
            [
                sys.executable,
                str(WORKER_SCRIPT),
                "run",
                "--seat",
                "claude",
                "--cwd",
                str(self.repo_dir),
                "--run-dir",
                str(wdir),
                "--prompt",
                "hang",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=self._env({"FAKE_CLAUDE_MODE": "slow_hang"}),
        )
        try:
            time.sleep(0.5)
            pw.send_signal(signal.SIGTERM)
            rc = pw.wait(timeout=10)
            self.assertEqual(rc, 128 + signal.SIGTERM)
        finally:
            if pw.poll() is None:
                pw.kill()
                pw.wait(timeout=5)
            if pw.stdout:
                pw.stdout.close()
            if pw.stderr:
                pw.stderr.close()
        wstate = json.loads((wdir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(wstate["rounds"]["t1"]["status"], "interrupted")


if __name__ == "__main__":
    unittest.main(verbosity=2)
