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

Before writing tasks, explore the target repository thoroughly so every task references **real file paths, real build/test commands, and concrete invariants**.

Follow these rules when designing tasks (see `omcl/schemas/queue.schema.json`):

1. **Keep the active `queue.json` scoped to ONE phase (3–8 tasks)** so a single `--loop` run has a clear milestone; place later phases in `.omcl/backlog.json`.
2. **Every task MUST be atomic, reviewable, and objectively verifiable**:
   - Concrete `description` naming exact files, functions, edge cases, and failure modes.
   - Explicit `acceptance_criteria` list that an independent Reviewer can verify pass/fail.
   - Exact `verification_commands` that compile and test the change on the host OS.
   - Accurate `depends_on` DAG links (no cycles; only list true prerequisites).
3. **Populate project-level metadata in `queue.json`**:
   - `context`: Locked architectural/product decisions so Implementor and Reviewer never contradict each other across fresh context windows.
   - `environment.path_prepend` & `environment.env`: Any non-default toolchain paths (e.g., MSYS2, virtualenv, Go/Rust/emsdk paths) required for `verification_commands` to succeed inside non-interactive agent subprocesses.
   - `implementor_rules` / `reviewer_rules`: Any repo-specific constraints (e.g., formatting, licensing, dual-target build parity).
4. **Assign model tier recommendations (`model_recommendations`) thoughtfully**:
   - **`smart`** (Opus / Neon): Architecture, security/auth/crypto, wire protocols, concurrency, complex algorithms, and security-sensitive reviews.
   - **`competent`** (Sonnet / Codex `gpt-6.2-sol` / Hydrogen): Well-bounded implementation, surgical bug fixes, UI shells, standard CRUD/API endpoints, Dockerfiles, docs, and routine reviews.
   - Tip: Assigning `implementor: "competent"` + `reviewer: "smart"` is often the best cost/quality balance for medium-risk tasks!

## Step 3: Verify `models.json` Matches Installed CLIs

Check which CLIs are installed (`agy`, `claude`, `codex`) and verify the exact model slugs in `.omcl/models.json`:
- For **`agy`**: run `agy models` to confirm exact IDs (e.g. `gemini-4-neon-high`, `claude-opus-5-5-high`, `gemini-4-hydrogen-medium`, `claude-sonnet-5-5-medium`).
- For **`claude`**: `opus` and `sonnet` aliases work out of the box.
- For **`codex`**: check `~/.codex/config.toml` for the active model slug (e.g. `gpt-6.2-sol`). Note that Codex's `smart` vs `competent` tiers differentiate via `model_reasoning_effort` (`high` vs `medium`); if you want true cross-provider smart/competent routing, configure `mixed_defaults` in `.omcl/models.json` and run with `--runner mixed`.

## Step 4: Validate & Dry-Run Before Launching

Always run these three checks before kicking off an unattended loop:

```bash
omcl validate
omcl status
omcl run --runner <agy|claude|codex|mixed> --dry-run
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

When the active phase finishes cleanly (`done=N/N`), review the git history, then promote the next phase:
```bash
omcl backlog
omcl promote --phase "Phase 2"
omcl validate
```
