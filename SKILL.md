---
name: omcl
description: Set up and operate OMCL (Orchestrated Maker-Checker Loop) — a Facilitator/Implementor/Reviewer JSON DAG task-queue runner for agy, claude, and codex with smart/competent model tiering, 3-attempt retries, and auto-stop on blocked.
---

# OMCL Skill

Use this skill whenever the user wants to orchestrate multi-step feature implementation in a repository using a Facilitator task queue with separate Implementor and Reviewer agents, up to 3 retry attempts, and tiered model routing (`smart` vs `competent`).

## Quick Workflow

1. **Install or locate OMCL**:
   - Check if `omcl` is on PATH (`omcl --help`), or clone `https://github.com/benjamin-t-brown/omcl.git` and run `pip install -e <omcl_dir>` (or invoke `python <omcl_dir>/omcl.py`).
2. **Initialize in the target repo**:
   - Run `omcl --repo <repo_root> init --project <name>` to create `.omcl/{queue.json,backlog.json,models.json,.gitignore}`.
3. **Author the Facilitator Queue**:
   - Follow `AGENT_SETUP.md` and `omcl/schemas/queue.schema.json`.
   - Put only the current phase in `.omcl/queue.json` and later phases in `.omcl/backlog.json`.
   - Include concrete `target_files`, checkable `acceptance_criteria`, real `verification_commands`, `environment.path_prepend` (if custom toolchains are needed), and `model_recommendations` (`smart` vs `competent`) per role.
4. **Validate & Dry-Run**:
   - Run `omcl --repo <repo_root> validate`, `omcl --repo <repo_root> status`, and `omcl --repo <repo_root> run --runner <agy|claude|codex|mixed> --dry-run`.
5. **Run & Monitor**:
   - Execute `omcl --repo <repo_root> run --runner <runner> --loop --auto-commit`.
   - The runner automatically retries up to `max_attempts` (3), passes reviewer feedback into subsequent attempts, and stops immediately if any task becomes `blocked`.
   - Inspect failures in `.omcl/runs/<TASK_ID>/attempt_<N>/`, resolve blockers, run `omcl unblock <ID> --reset-attempts --note "..."`, and resume.
   - Promote future phases via `omcl promote --phase "Phase 2"`.
