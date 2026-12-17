---
name: omcl
description: Set up and operate OMCL (Orchestrated Maker-Checker Loop) — a Facilitator/Implementor/Reviewer JSON DAG task-queue runner for agy, claude, codex, and opencode with smart/competent model tiering, retries, and auto-stop on blocked.
---

# OMCL Skill

Use this skill whenever the user wants to orchestrate multi-step feature implementation in a repository using a Facilitator task queue with separate Implementor and Reviewer agents, up to 3 retry attempts, and tiered model routing (`smart` vs `competent`).

## Quick Workflow

1. **Install or locate OMCL**:
   - Check if `omcl` is on PATH (`omcl --help`), or clone `https://github.com/benjamin-t-brown/omcl.git` and run `pip install -e <omcl_dir>` (or invoke `python <omcl_dir>/omcl.py`).
2. **Initialize in the target repo**:
   - Run `omcl --repo <repo_root> init --project <name>` to create `.omcl/{queue.json,backlog.json,models.json,.gitignore}`.
3. **Act as Facilitator (Research, Design, Then Author Small Tasks)**:
   - **Do research, codebase exploration, and design docs yourself** as the Facilitator once per phase (keep `context` concise since it is re-sent to every agent run) — do not burn Implementor sessions on open-ended exploration or design docs.
   - Follow `AGENT_SETUP.md` and `omcl/schemas/queue.schema.json`.
   - Prefer smaller focused tasks when a feature splits cleanly (to limit $O(N^2)$ context growth), without artificially fragmenting cohesive work; when a cohesive task will run longer, flag it upfront to the user and in task notes.
   - Default bounded tasks to `implementor: "competent"` + `reviewer: "competent"` and `max_attempts: 2` (reserve `reviewer: "smart"` and `max_attempts: 3` for architecture/security/concurrency/protocol tasks); lower effort (`low`/`medium`) on `competent` implementors and avoid `xhigh`.
   - Spread quota with cross-runner pairs (`--implementor-runner opencode --reviewer-runner agy`, `--implementor-runner codex --reviewer-runner claude`, etc.) and tight `verification_commands` (build + test) so broken builds fail before review.
   - Put only the current phase in `.omcl/queue.json` and later phases in `.omcl/backlog.json`.
   - Include concrete `target_files`, checkable `acceptance_criteria`, real `verification_commands`, `environment.path_prepend` / `environment.env` (if custom toolchains or silent/headless flags are needed), and `model_recommendations` (`smart` vs `competent`) per role.
4. **Validate & Dry-Run**:
   - Run `omcl --repo <repo_root> validate`, `omcl --repo <repo_root> status`, and `omcl --repo <repo_root> run --runner <agy|claude|codex|opencode|mixed> --dry-run`.
5. **Run & Monitor**:
   - Execute `omcl --repo <repo_root> run --runner <runner> --loop --auto-commit`.
   - The runner automatically retries up to `max_attempts` (3), passes reviewer feedback into subsequent attempts, and stops immediately if any task becomes `blocked`.
   - Inspect failures in `.omcl/runs/<TASK_ID>/attempt_<N>/`, resolve blockers, run `omcl unblock <ID> --reset-attempts --note "..."`, and resume.
   - Promote future phases via `omcl promote --phase "Phase 2"`.
6. **Stopping a run**:
   - OMCL passes `--standalone` to `opencode run`, so stopping `omcl run` ends the agent and everything it started. If a runner config attaches to a server instead (`--server <url>`) or an older omcl was used, killing `omcl` does not stop an `opencode` implementor: its session keeps running inside `opencode serve --service`. Run `opencode session list` in the repo, then `opencode session delete <id>` (export it first if you want the transcript), kill the session's leftover child processes, and never kill the service itself. Then `omcl block <ID> --reason "..."`. Full steps: `AGENT_SETUP.md` → "Stopping a Run".
