# Adopting OMCL in Another Repository (Agent Playbook)

If you are an AI coding agent asked to set up **OMCL (Orchestrated Maker–Checker Loop)** in a target repository, follow this playbook step-by-step.

## Step 1: Install or Vendor OMCL

Choose whichever fits the target repository:

- **Option A — External tool (recommended, keeps target repo clean):**
  ```bash
  git clone https://github.com/benjamin-t-brown/omcl.git /path/to/omcl
  pip install -e /path/to/omcl
  cd /path/to/target-repo
  omcl init --project <repo-name>
  ```
- **Option B — Vendored inside the target repo:**
  Copy `omcl/` (package dir) and `omcl.py` into `<target-repo>/tools/omcl/` (or `<target-repo>/orchestrator/`), then run:
  ```bash
  python tools/omcl/omcl.py --repo . --state-dir .omcl init --project <repo-name>
  ```

This creates `.omcl/` containing:
- `.omcl/queue.json` — active phase queue (what `omcl run --loop` executes now)
- `.omcl/backlog.json` — future phases held until promoted via `omcl promote`
- `.omcl/models.json` — tier-to-CLI model mappings (`smart` vs `competent`)
- `.omcl/.gitignore` — ignores `.omcl/runs/` attempt logs

## Step 2: Act as the Facilitator & Populate `.omcl/queue.json`

Before writing tasks, **you (the Facilitator) own research, codebase exploration, and design** — do NOT queue open-ended research or design-doc tasks to Implementor agents:
- Explore the target repository yourself, write any design docs with the user interactively, and pinpoint **exact file paths, symbol/function names, line numbers, build/test commands, and concrete invariants** before writing `.omcl/queue.json`.
- **Prefer smaller, focused tasks when a feature splits cleanly**, since long sessions accumulate larger context ($O(N^2)$ token cost). However, do **not** artificially fragment cohesive work just to hit a time cap (splitting tightly coupled code adds handoff overhead for both Facilitator and Reviewer). When a cohesive task will legitimately run longer (~15–30 min), **flag it explicitly** to the user and in the task's `model_recommendations.rationale` / notes so expectations and budgets are clear upfront.

Follow these rules when designing tasks (see `omcl/schemas/queue.schema.json`):

1. **Keep the active `queue.json` scoped to ONE phase (3–8 small tasks)** so a single `--loop` run has a clear milestone; place later phases in `.omcl/backlog.json`.
2. **Every task MUST be atomic, reviewable, and objectively verifiable**:
   - Concrete `description` naming exact files, functions/line ranges, edge cases, and failure modes so the Implementor spends zero turns hunting through the repo.
   - Explicit `acceptance_criteria` list that an independent Reviewer can verify pass/fail.
   - Exact `verification_commands` that compile and test the change on the host OS.
   - Accurate `depends_on` DAG links (no cycles; only list true prerequisites).
3. **Populate project-level metadata in `queue.json` (once per phase)**:
   - `context`: Keep locked architectural/product decisions **concise** — `context` is injected into every Implementor and Reviewer prompt. Do one thorough Facilitator research/design pass per phase rather than re-facilitating per task.
   - `environment.path_prepend` & `environment.env`: Any non-default toolchain paths (e.g., MSYS2, virtualenv, Go/Rust/emsdk paths) and headless/silent env vars required for `verification_commands` to succeed inside non-interactive agent subprocesses.
   - `defaults.max_attempts`: Default to **`2`** (reserve `3` only for genuinely hard/uncertain tasks) and write tight `verification_commands` (build + test) so OMCL's pre-review verification gate catches failures before spending a Reviewer turn.
   - `implementor_rules` / `reviewer_rules`: Any repo-specific constraints (e.g., formatting, licensing, dual-target build parity).
4. **Assign model tier recommendations (`model_recommendations`) & runners thoughtfully**:
   - **Default bounded tasks to `implementor: "competent"` + `reviewer: "competent"`** — reserving `reviewer: "smart"` for architecture, security, concurrency, memory-model, or protocol tasks prevents smart-tier quota leaks on routine diffs.
   - **Lower effort on `competent` implementors**: use `low` (mechanical/bounded tasks) or `medium`, reserve `high` for `smart` reviewers/facilitator, and avoid `xhigh` across the board.
   - **Cross-runner to spread quota & catch more bugs**: use `--implementor-runner codex --reviewer-runner agy` (or `claude`), and rotate toward whichever provider has headroom so no single subscription eats both sides.

## Step 3: Verify `models.json` Matches Installed CLIs

Check which CLIs are installed (`agy`, `claude`, `codex`, `opencode`) and verify the exact model slugs in `.omcl/models.json`:
- For **`agy`**: run `agy models` to confirm exact IDs (e.g. `gemini-4-neon-high`, `claude-opus-5-5-high`, `gemini-4-hydrogen-medium`, `claude-sonnet-5-5-medium`).
- For **`claude`**: `opus` and `sonnet` aliases work out of the box.
- For **`codex`**: check `~/.codex/config.toml` for the active model slug (e.g. `gpt-6.2-sol`). Note that Codex's `smart` vs `competent` tiers differentiate via `model_reasoning_effort` (`high` vs `low`); if you want true cross-provider smart/competent routing, configure `mixed_defaults` in `.omcl/models.json` and run with `--runner mixed`.
- For **`opencode`**: runs `opencode run --model <model>` with the prompt on stdin (plain stdout JSON parsed by `extract_structured_json`). Its `competent` tier maps to `deepseek-v4.1-flash` and `smart` is intentionally left unset — use it for `competent`/implementor tasks via `mixed_defaults.competent` or `--implementor-runner opencode` (or pass `--smart-model` explicitly if needed).

## Step 4: Validate & Dry-Run Before Launching

Always run these three checks before kicking off an unattended loop:

```bash
omcl validate
omcl status
omcl run --runner <agy|claude|codex|opencode|mixed> --dry-run
```

Confirm:
- `validate` exits 0 (acyclic DAG, valid tiers, all required fields populated).
- `--dry-run` prints valid commands for both Implementor and Reviewer.

## Step 5: Execute, Monitor & Facilitate

```bash
# Run Phase 1 automatically (stops immediately if any task hits `blocked`)
omcl run --runner mixed --loop --auto-commit
```

When a task becomes `blocked`:
1. Inspect `.omcl/runs/<TASK_ID>/attempt_<N>/` (`implementor_stderr.log`, `implementor_result.json`, `reviewer_result.json`).
2. Fix the environmental blocker or refine the task specification in `.omcl/queue.json`.
3. Unblock and resume:
   ```bash
   omcl unblock <TASK_ID> --reset-attempts --note "Resolved blocker: ..."
   omcl run --runner mixed --loop --auto-commit
   ```

### Stopping a Run (and Runaway `opencode` Sessions)

OMCL runs `opencode run --standalone` by default, so each agent gets a private server inside omcl's process tree; on Windows the kill-on-close job object (`omcl/winjob.py`) ends that server and everything the agent started when omcl exits, is killed, or times out. Stopping `omcl run` is enough.

Without `--standalone` (older omcl, or `--server <url>` in the runner's `extra_args`), `opencode run` attaches to the always-on background service (`opencode serve --service`), and the agent session keeps running inside that service, launching builds, emulators and debuggers, after omcl has exited. The job object cannot reach these processes because the service is not omcl's child.

To stop such a run cleanly:
1. Stop the `omcl run` process.
2. From the target repo, find the session: `opencode session list` (newest first; titles match the task).
3. Optionally keep its transcript: `opencode session export <session_id> > <scratch>/session.json`.
4. Stop it: `opencode session delete <session_id>`. This ends only that session; your other opencode sessions are unaffected.
5. Kill any leftover processes the session spawned (children of `opencode-pty`, emulators, debuggers, dev servers), then re-check after ~20 s that nothing respawns.
6. Do **not** kill `opencode serve --service` itself, since the user's interactive sessions live there.
7. Record the interruption: `omcl block <TASK_ID> --reason "Stopped by user: ..."`. Partial implementor edits stay uncommitted in the working tree; inspect them before the next run (auto-commit would sweep them into the next task's commit).

When the active phase finishes cleanly (`done=N/N`), review the git history, then promote the next phase:
```bash
omcl backlog
omcl promote --phase "Phase 2"
omcl validate
```
