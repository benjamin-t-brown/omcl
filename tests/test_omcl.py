#!/usr/bin/env python3
"""Unit tests for OMCL (Orchestrated Maker-Checker Loop)."""

from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any

from omcl import cli as omcl


def make_sample_queue() -> dict[str, Any]:
    return {
        "version": 1,
        "project": "sample-repo",
        "context": {"language": "Python"},
        "environment": {"path_prepend": [], "env": {"OMCL_TEST_VAR": "1"}},
        "implementor_rules": ["Keep diffs minimal."],
        "reviewer_rules": ["Verify edge cases."],
        "defaults": {"max_attempts": 3},
        "tasks": [
            {
                "id": "T1",
                "phase": "Phase 1",
                "title": "First task",
                "description": "Implement T1",
                "depends_on": [],
                "target_files": ["src/a.py"],
                "acceptance_criteria": ["T1 works"],
                "verification_commands": ["pytest"],
                "model_recommendations": {"implementor": "smart", "reviewer": "smart"},
                "max_attempts": 3,
                "status": "pending",
                "attempts": 0,
                "blocked_reason": None,
                "history": [],
            },
            {
                "id": "T2",
                "phase": "Phase 1",
                "title": "Second task",
                "description": "Implement T2",
                "depends_on": ["T1"],
                "target_files": ["src/b.py"],
                "acceptance_criteria": ["T2 works"],
                "verification_commands": ["pytest"],
                "model_recommendations": {"implementor": "competent", "reviewer": "competent"},
                "max_attempts": 3,
                "status": "pending",
                "attempts": 0,
                "blocked_reason": None,
                "history": [],
            },
        ],
    }


class TestOMCL(unittest.TestCase):
    def setUp(self) -> None:
        self.models_cfg = omcl.load_json(omcl.DEFAULT_MODELS_TEMPLATE)

    def test_init_and_validate_in_fresh_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "demo-app"
            repo.mkdir()
            rc_init = omcl.main(["--repo", str(repo), "--color", "never", "init", "--project", "demo-app"])
            self.assertEqual(rc_init, 0)
            self.assertTrue((repo / ".omcl" / "queue.json").exists())
            self.assertTrue((repo / ".omcl" / "backlog.json").exists())
            self.assertTrue((repo / ".omcl" / "models.json").exists())
            self.assertTrue((repo / ".omcl" / ".gitignore").exists())

            rc_val = omcl.main(["--repo", str(repo), "--color", "never", "validate"])
            self.assertEqual(rc_val, 0)

            rc_status = omcl.main(["--repo", str(repo), "--color", "never", "status"])
            self.assertEqual(rc_status, 0)

    def test_cycle_detection(self) -> None:
        q = make_sample_queue()
        q["tasks"][0]["depends_on"] = ["T2"]
        errors = omcl.validate_queue(q, self.models_cfg)
        self.assertTrue(any("cycle" in e.lower() for e in errors))

    def test_runner_model_resolution_and_aliases(self) -> None:
        agv_smart = omcl.resolve_model(self.models_cfg, "agv", "smart")
        agy_smart = omcl.resolve_model(self.models_cfg, "agy", "smart")
        self.assertEqual(agv_smart.runner, "agy")
        self.assertEqual(agv_smart.model, agy_smart.model)

        claude_comp = omcl.resolve_model(self.models_cfg, "claude", "competent")
        self.assertEqual(claude_comp.runner, "claude")
        self.assertEqual(claude_comp.model, "sonnet")

        codex_comp = omcl.resolve_model(self.models_cfg, "codex", "competent")
        self.assertEqual(codex_comp.runner, "codex")
        self.assertEqual(codex_comp.model, "gpt-6.2-sol")

        mixed_smart = omcl.resolve_model(self.models_cfg, "mixed", "smart")
        mixed_comp = omcl.resolve_model(self.models_cfg, "mixed", "competent")
        self.assertEqual(mixed_smart.runner, "agy")
        self.assertEqual(mixed_comp.runner, "codex")

    def test_cli_command_builders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            for runner in ("agy", "claude", "codex"):
                resolved = omcl.resolve_model(self.models_cfg, runner, "smart")
                cmd_impl = omcl.build_cli_command(
                    resolved,
                    self.models_cfg,
                    "implementor",
                    omcl.IMPLEMENTOR_SCHEMA_PATH,
                    repo,
                    prompt_text="hello world",
                )
                cmd_rev = omcl.build_cli_command(
                    resolved,
                    self.models_cfg,
                    "reviewer",
                    omcl.REVIEWER_SCHEMA_PATH,
                    repo,
                    prompt_text="review this",
                )
                self.assertEqual(cmd_impl[0], resolved.executable)
                self.assertEqual(cmd_rev[0], resolved.executable)
                if runner == "agy":
                    self.assertTrue(any(a.startswith("--print=") for a in cmd_impl))
                    self.assertNotIn("--print", cmd_impl)
                if runner == "codex":
                    self.assertEqual(cmd_impl[1], "exec")
                    self.assertEqual(cmd_impl[-1], "-")
                    self.assertFalse("--sandbox" in cmd_impl and "--approve-for-me" in cmd_impl)
                if runner == "claude":
                    self.assertIn("--tools", cmd_rev)
                    schema_arg = cmd_impl[cmd_impl.index("--json-schema") + 1]
                    self.assertNotIn("$schema", json.loads(schema_arg))

    def test_subprocess_env_injection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            q = make_sample_queue()
            q["environment"]["path_prepend"] = [tmp]
            q["environment"]["env"] = {"CUSTOM_FOO": "bar"}
            env = omcl.build_subprocess_env(q)
            self.assertEqual(env["CUSTOM_FOO"], "bar")
            self.assertTrue(env["PATH"].startswith(tmp))

    def test_extract_structured_json_wrappers(self) -> None:
        inner = {
            "verdict": "APPROVE",
            "summary": "Looks good",
            "acceptance_checks": [],
            "issues": [],
            "blocked_reason": None,
        }
        env1 = json.dumps({"type": "result", "structured_output": inner})
        self.assertEqual(omcl.extract_structured_json(env1, {"verdict", "summary"}), inner)
        env2 = json.dumps({"result": "```json\n" + json.dumps(inner) + "\n```"})
        self.assertEqual(omcl.extract_structured_json(env2, {"verdict", "summary"}), inner)

    def test_retry_then_approve_on_third_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            paths = omcl.resolve_workspace_paths(repo=repo)
            omcl.atomic_write_json(paths.queue_path, make_sample_queue())

            calls: list[tuple[str, int, str]] = []
            impl_count = 0
            rev_count = 0

            def fake_exec(resolved, models_cfg, queue_data, role, prompt, schema_path, repo_root, attempt_dir, timeout, yolo):
                nonlocal impl_count, rev_count
                if role == "implementor":
                    impl_count += 1
                    calls.append((role, impl_count, prompt))
                    return omcl.AgentInvocationResult(
                        ok=True,
                        exit_code=0,
                        parsed={
                            "status": "DONE",
                            "summary": f"Attempt {impl_count} done",
                            "files_changed": ["src/a.py"],
                            "checks_run": [],
                            "blocked_reason": None,
                        },
                        stdout="",
                        stderr="",
                        error=None,
                        command=["mock"],
                        duration_sec=0.1,
                    )
                rev_count += 1
                calls.append((role, rev_count, prompt))
                if rev_count < 3:
                    return omcl.AgentInvocationResult(
                        ok=True,
                        exit_code=0,
                        parsed={
                            "verdict": "REQUEST_CHANGES",
                            "summary": f"Fix issue #{rev_count}",
                            "acceptance_checks": [],
                            "issues": [
                                {
                                    "severity": "major",
                                    "file": "src/a.py",
                                    "description": f"Bug #{rev_count}",
                                    "required_fix": f"Fix bug #{rev_count}",
                                }
                            ],
                            "blocked_reason": None,
                        },
                        stdout="",
                        stderr="",
                        error=None,
                        command=["mock"],
                        duration_sec=0.1,
                    )
                return omcl.AgentInvocationResult(
                    ok=True,
                    exit_code=0,
                    parsed={
                        "verdict": "APPROVE",
                        "summary": "All fixed",
                        "acceptance_checks": [{"criterion": "T1 works", "passed": True, "evidence": "ok"}],
                        "issues": [],
                        "blocked_reason": None,
                    },
                    stdout="",
                    stderr="",
                    error=None,
                    command=["mock"],
                    duration_sec=0.1,
                )

            outcome = omcl.run_single_task(
                paths=paths,
                models_cfg=self.models_cfg,
                task_id="T1",
                impl_runner="agy",
                rev_runner="claude",
                executor=fake_exec,
            )
            self.assertEqual(outcome, "done")
            saved = omcl.load_json(paths.queue_path)
            self.assertEqual(saved["tasks"][0]["status"], "done")
            self.assertEqual(saved["tasks"][0]["attempts"], 3)
            attempt2_prompt = [p for r, c, p in calls if r == "implementor" and c == 2][0]
            self.assertIn("Bug #1", attempt2_prompt)
            self.assertIn("Keep diffs minimal.", attempt2_prompt)
            self.assertEqual(omcl.find_next_runnable_task(saved)["id"], "T2")

    def test_blocks_after_three_failed_attempts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            paths = omcl.resolve_workspace_paths(repo=repo)
            omcl.atomic_write_json(paths.queue_path, make_sample_queue())

            def always_reject(resolved, models_cfg, queue_data, role, prompt, schema_path, repo_root, attempt_dir, timeout, yolo):
                if role == "implementor":
                    return omcl.AgentInvocationResult(
                        ok=True,
                        exit_code=0,
                        parsed={"status": "DONE", "summary": "tried", "files_changed": [], "checks_run": [], "blocked_reason": None},
                        stdout="",
                        stderr="",
                        error=None,
                        command=["mock"],
                        duration_sec=0.1,
                    )
                return omcl.AgentInvocationResult(
                    ok=True,
                    exit_code=0,
                    parsed={"verdict": "REQUEST_CHANGES", "summary": "Still broken", "acceptance_checks": [], "issues": [], "blocked_reason": None},
                    stdout="",
                    stderr="",
                    error=None,
                    command=["mock"],
                    duration_sec=0.1,
                )

            outcome = omcl.run_single_task(
                paths=paths,
                models_cfg=self.models_cfg,
                task_id="T1",
                impl_runner="codex",
                rev_runner="codex",
                executor=always_reject,
            )
            self.assertEqual(outcome, "blocked")
            saved = omcl.load_json(paths.queue_path)
            self.assertEqual(saved["tasks"][0]["status"], "blocked")
            self.assertEqual(saved["tasks"][0]["attempts"], 3)
            self.assertIsNone(omcl.find_next_runnable_task(saved))

    def test_early_blocked_and_unblock_and_promote(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            paths = omcl.resolve_workspace_paths(repo=repo)
            sample = make_sample_queue()
            q_only = copy.deepcopy(sample)
            q_only["tasks"] = [sample["tasks"][0]]
            b_only = {"version": 1, "project": "sample-repo", "tasks": [sample["tasks"][1]]}
            omcl.atomic_write_json(paths.queue_path, q_only)
            omcl.atomic_write_json(paths.backlog_path, b_only)

            call_count = 0

            def immediate_block(resolved, models_cfg, queue_data, role, prompt, schema_path, repo_root, attempt_dir, timeout, yolo):
                nonlocal call_count
                call_count += 1
                return omcl.AgentInvocationResult(
                    ok=True,
                    exit_code=0,
                    parsed={"status": "BLOCKED", "summary": "Missing key", "files_changed": [], "checks_run": [], "blocked_reason": "API key missing"},
                    stdout="",
                    stderr="",
                    error=None,
                    command=["mock"],
                    duration_sec=0.1,
                )

            outcome = omcl.run_single_task(
                paths=paths,
                models_cfg=self.models_cfg,
                task_id="T1",
                impl_runner="agy",
                rev_runner="agy",
                executor=immediate_block,
            )
            self.assertEqual(outcome, "blocked")
            self.assertEqual(call_count, 1)

            rc_unblock = omcl.main(["--repo", str(repo), "--color", "never", "unblock", "T1", "--reset-attempts", "--note", "Added key"])
            self.assertEqual(rc_unblock, 0)
            self.assertEqual(omcl.load_json(paths.queue_path)["tasks"][0]["status"], "pending")

            rc_promote = omcl.main(["--repo", str(repo), "--color", "never", "promote", "--task", "T2"])
            self.assertEqual(rc_promote, 0)
            self.assertEqual([t["id"] for t in omcl.load_json(paths.queue_path)["tasks"]], ["T1", "T2"])

    def test_color_and_default_stop_on_blocked(self) -> None:
        omcl.configure_color("always")
        self.assertIn("\x1b[1;32m", omcl.format_status_badge("done"))
        self.assertIn("\x1b[1;31m", omcl.format_status_badge("blocked"))
        omcl.configure_color("never")
        self.assertEqual(omcl.format_status_badge("done"), "done")

        parser = omcl.build_arg_parser()
        args = parser.parse_args(["run", "--runner", "agy", "--loop"])
        self.assertFalse(args.continue_on_blocked)


    def test_bookkeeping_fields_may_be_omitted_but_not_malformed(self) -> None:
        queue = make_sample_queue()
        for field in ("attempts", "history"):
            del queue["tasks"][0][field]
        self.assertEqual(omcl.validate_queue(queue, self.models_cfg), [])
        queue["tasks"][0]["attempts"] = -1
        queue["tasks"][1]["history"] = "none"
        errors = omcl.validate_queue(queue, self.models_cfg)
        self.assertTrue(any("T1: attempts" in e for e in errors), errors)
        self.assertTrue(any("T2: history" in e for e in errors), errors)

    def _review_retry_run(self, first_review: Any) -> tuple[str, list[str], dict[str, Any]]:
        with tempfile.TemporaryDirectory() as tmp:
            paths = omcl.resolve_workspace_paths(repo=Path(tmp))
            omcl.atomic_write_json(paths.queue_path, make_sample_queue())
            calls: list[str] = []

            def executor(resolved, models_cfg, queue_data, role, *rest):
                calls.append(role)
                if role == "implementor":
                    return omcl.AgentInvocationResult(
                        ok=True,
                        exit_code=0,
                        parsed={"status": "DONE", "summary": "done", "files_changed": [], "checks_run": [], "blocked_reason": None},
                        stdout="",
                        stderr="",
                        error=None,
                        command=["mock"],
                        duration_sec=0.1,
                    )
                if calls.count("reviewer") == 1:
                    return first_review
                return omcl.AgentInvocationResult(
                    ok=True,
                    exit_code=0,
                    parsed={"verdict": "APPROVE", "summary": "ok", "acceptance_checks": [], "issues": [], "blocked_reason": None},
                    stdout="",
                    stderr="",
                    error=None,
                    command=["mock"],
                    duration_sec=0.1,
                )

            outcome = omcl.run_single_task(
                paths=paths,
                models_cfg=self.models_cfg,
                task_id="T1",
                impl_runner="claude",
                rev_runner="claude",
                executor=executor,
            )
            return outcome, calls, omcl.load_json(paths.queue_path)["tasks"][0]

    def test_reviewer_without_valid_json_is_retried_once_in_the_same_attempt(self) -> None:
        crashed = omcl.AgentInvocationResult(
            ok=False,
            exit_code=1,
            parsed=None,
            stdout="",
            stderr="",
            error="claude exited with code 1 and no valid JSON result.",
            command=["mock"],
            duration_sec=0.1,
        )
        outcome, calls, task = self._review_retry_run(crashed)
        self.assertEqual(outcome, "done")
        self.assertEqual(calls, ["implementor", "reviewer", "reviewer"])
        self.assertEqual(task["attempts"], 1)
        self.assertIn("no valid JSON", task["history"][0]["reviewer_retry_error"])

    def test_reviewer_timeout_is_not_retried(self) -> None:
        timed_out = omcl.AgentInvocationResult(
            ok=False,
            exit_code=124,
            parsed=None,
            stdout="",
            stderr="",
            error="reviewer timed out after 1s",
            command=["mock"],
            duration_sec=1.0,
        )
        outcome, calls, task = self._review_retry_run(timed_out)
        self.assertEqual(calls[:3], ["implementor", "reviewer", "implementor"])
        self.assertNotIn("reviewer_retry_error", task["history"][0])

    def test_prompts_forbid_unbounded_filesystem_searches(self) -> None:
        queue = make_sample_queue()
        task = queue["tasks"][0]
        impl = omcl.build_implementor_prompt(queue, task, 1, 3)
        rev = omcl.build_reviewer_prompt(queue, task, 1, 3, {"status": "DONE"}, "", "")
        for prompt in (impl, rev):
            self.assertIn(omcl.BOUNDED_COMMANDS_RULE, prompt)
            self.assertIn("never `find /`", prompt)

    def test_run_defaults_missing_attempts_and_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = omcl.resolve_workspace_paths(repo=Path(tmp))
            sample = make_sample_queue()
            for field in ("attempts", "history"):
                del sample["tasks"][0][field]
            omcl.atomic_write_json(paths.queue_path, sample)

            def blocked(resolved, models_cfg, queue_data, role, *rest):
                return omcl.AgentInvocationResult(
                    ok=True,
                    exit_code=0,
                    parsed={"status": "BLOCKED", "summary": "x", "files_changed": [], "checks_run": [], "blocked_reason": "stop"},
                    stdout="",
                    stderr="",
                    error=None,
                    command=["mock"],
                    duration_sec=0.1,
                )

            outcome = omcl.run_single_task(
                paths=paths,
                models_cfg=self.models_cfg,
                task_id="T1",
                impl_runner="codex",
                rev_runner="codex",
                executor=blocked,
            )
            self.assertEqual(outcome, "blocked")
            saved = omcl.load_json(paths.queue_path)["tasks"][0]
            self.assertEqual(saved["attempts"], 1)
            self.assertEqual(len(saved["history"]), 1)

    def test_duration_formatting(self) -> None:
        self.assertEqual(omcl.format_duration(12.34), "12.3s")
        self.assertEqual(omcl.format_duration(125), "2m 05s")
        self.assertEqual(omcl.format_duration(3725), "1h 02m 05s")


if __name__ == "__main__":
    unittest.main()
