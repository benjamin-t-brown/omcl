# OMCL - Orchestrated Maker-Checker Loop

This repo provides a simple way for you to run long running AI tasks with retries and validation, regardless of which model or provider you have access to.  For example, you can have a facilitator Opus agent design a project for you and split it into tasks on OMCL's task queue, then have that facilitator run the provided python loop script with codex Sol 6.2 Medium as an implementor and Gemeni Neon High as a reviewer, and iterate until the task is complete or it hits limits.  Useful for larger projects.  Total overkill for smaller tweaks.

> **Are you an AI agent setting up OMCL in another repository?** Read [`AGENT_SETUP.md`](AGENT_SETUP.md) (or load [`SKILL.md`](SKILL.md)).

If you are implementing a long running task on a repo where you have need for a loop, and you have subscriptions to one or more of OpenAI, Google, or Anthropic, this tool allows you to do that autonomously while saving tokens.  You use a smart model to facilitate and create tasks, and sub agents to implement and review those tasks.

## How It Works

1. **Facilitator** breaks a product plan into atomic, reviewable, dependency-ordered tasks in `.omcl/queue.json` (holding later phases in `.omcl/backlog.json`), tagging each task's Implementor and Reviewer with a model tier:
   - **`smart`** - high-reasoning models (e.g., Claude Opus, Google Gemini 4 Neon) for architecture, security, protocols, concurrency, and critical reviews.
   - **`competent`** - fast, capable models (e.g., Claude Sonnet, OpenAI `gpt-6.2-sol` / Codex, Google Gemini 4 Hydrogen) for bounded features, refactors, UI, and standard reviews.
2. **Implementor Agent** receives the task spec, locked project decisions, acceptance criteria, verification commands, and (on retries) previous reviewer feedback. It edits code, runs tests, and returns structured JSON (`DONE`, `FAILED`, or `BLOCKED`).
3. **Reviewer Agent** starts in a **fresh context**, inspects `git diff` and acceptance criteria independently without modifying source files, runs verification checks, and returns structured JSON (`APPROVE`, `REQUEST_CHANGES`, or `BLOCKED`).
4. **Retries & Circuit Breaker**:
   - Failed attempts or `REQUEST_CHANGES` feed structured issues back into the next Implementor attempt, up to **`max_attempts` (default: 3)**.
   - Exhausting 3 attempts—or receiving an explicit `BLOCKED` from either agent—marks the task `blocked` and **stops `--loop` automatically** (pass `--continue-on-blocked` to override).
   - Every transition prints live ANSI-colored status updates (`green` done/approved, `cyan` active/ready, `yellow` failed/request-changes, `red` blocked).

## Installation

Python 3.10+ stdlib only (no `pip` dependencies required):

```bash
# Option 1: Editable install (exposes `omcl` globally)
git clone https://github.com/benjamin-t-brown/omcl.git
pip install -e ./omcl

# Option 2: Run directly with zero install
python /path/to/omcl/omcl.py --repo /path/to/your-project status
```

## Quick Start in Any Project

```bash
cd /path/to/your-project

# 1. Scaffold .omcl/ (queue.json, backlog.json, models.json, .gitignore)
omcl init --project my-app

# 2. Edit .omcl/queue.json (define Phase 1 tasks) and .omcl/backlog.json (later phases)
#    and verify your DAG & schema:
omcl validate
omcl status

# 3. Preview commands for your chosen CLI runner
omcl next --runner agy
omcl next --runner claude
omcl next --runner codex
omcl next --runner opencode
omcl next --runner mixed

# 4. Run one task or loop through the active phase (auto-stops on blocked)
omcl run --runner agy --loop --auto-commit
omcl run --runner codex --loop --auto-commit
omcl run --runner claude --loop --auto-commit
omcl run --runner opencode --loop --auto-commit
omcl run --runner mixed --loop --auto-commit

# Cross-CLI review (e.g. OpenCode/DeepSeek or Codex implements, Claude/AGY reviews)
omcl run --implementor-runner opencode --reviewer-runner agy --loop --auto-commit
omcl run --implementor-runner codex --reviewer-runner claude --loop --auto-commit

# 5. Once Phase 1 is complete, promote Phase 2 from backlog.json
omcl backlog
omcl promote --phase "Phase 2"
```

## Managing Blocked Tasks

```bash
omcl status
omcl unblock P1-01 --reset-attempts --note "Installed missing toolchain"
omcl block P2-03 --reason "Waiting on API credentials"
omcl reset P1-01 --clear-history
```

## Customizing Models & Project Environment

- **Models (`.omcl/models.json`)**: Customize exact model slugs for `agy`, `claude`, `codex`, `opencode`, and `mixed_defaults`, or override at runtime with `--smart-model` / `--competent-model`. Note that `opencode` defaults `competent` to `deepseek-v4.1-flash` with `smart` unset (intended for `competent` / implementor runs via `mixed_defaults` or `--implementor-runner opencode`).
- **Environment & Project Rules (`.omcl/queue.json`)**:
  - `context`: Key-value locked decisions injected into every agent prompt.
  - `environment.path_prepend` / `environment.env`: Directories prepended to `PATH` and environment variables injected into agent subprocesses (e.g., MSYS2, emsdk, virtualenv bin dirs).
  - `implementor_rules` / `reviewer_rules`: Extra project-specific instructions appended to prompts.

## License

MIT — see [`LICENSE`](LICENSE).

## Safety and verification

- **Process trees (Windows):** every agent CLI and verification command runs in a kill-on-close Job Object (`omcl/winjob.py`). A timeout or Ctrl+C ends the agent's whole process tree, including shells, servers and browsers it started, not only the direct child.
- **One writer at a time:** `omcl run` (without `--dry-run`), `promote`, `unblock`, `block` and `reset` take a lease file, `run.lock` in the state directory, holding the owner's pid. A second command exits with code 3 while a live owner holds it; a lease left by a dead process is replaced.
- **Supervisor-run verification gate:** with `--verify-gate` (or `"defaults": {"verify_gate": true}` in `queue.json`), OMCL runs each task's `verification_commands` in the shell itself after the implementor finishes. A failure spends the attempt without a review and its output tail is fed to the next attempt; on success the results are shown to the reviewer. `--verify-timeout` bounds each command (default 1800 s). Commands must be real shell commands.
- **Wall-clock budget:** the implementor prompt states the `--timeout` as wall-clock minutes, tells the agent to check the clock, and says that stopping early with criteria unmet fails the attempt.
