#!/usr/bin/env python3
"""OMCL — Orchestrated Maker-Checker Loop.

Generic, zero-dependency Python task-queue orchestrator for coding agents.
Runs an Implementor -> Reviewer loop over a JSON DAG task queue using
`agy` (alias `agv`), `claude`, `codex`, or `mixed` runners, mapping each task's
`smart` / `competent` model tier recommendations via `models.json`.

Design guarantees:
- Up to `max_attempts` (default 3) retries per task, feeding reviewer issues
  and failure output into each subsequent Implementor attempt.
- Immediate `blocked` transition when either agent reports `BLOCKED`
  (external/environmental/spec blocker), without wasting retries.
- `--loop` stops immediately on `blocked` by default (`--continue-on-blocked`
  overrides).
- Atomic JSON state writes and per-attempt prompt/log/result archival.
- Completely project-agnostic: target any repository via `--repo` + `--state-dir`
  (defaults to `<repo>/.omcl` or `<repo>/orchestrator` if present).
"""

from __future__ import annotations

import argparse
import ctypes
import dataclasses
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

from . import winjob
from .lease import Lease, LeaseHeld

PACKAGE_DIR = Path(__file__).resolve().parent
SCHEMAS_DIR = PACKAGE_DIR / "schemas"
TEMPLATES_DIR = PACKAGE_DIR / "templates"

IMPLEMENTOR_SCHEMA_PATH = SCHEMAS_DIR / "implementor_result.schema.json"
REVIEWER_SCHEMA_PATH = SCHEMAS_DIR / "reviewer_result.schema.json"
DEFAULT_MODELS_TEMPLATE = TEMPLATES_DIR / "models.json"
DEFAULT_QUEUE_TEMPLATE = TEMPLATES_DIR / "queue.example.json"
DEFAULT_BACKLOG_TEMPLATE = TEMPLATES_DIR / "backlog.example.json"
LEASE_NAME = "run.lock"

RUNNER_ALIASES = {
    "agy": "agy",
    "agv": "agy",
    "claude": "claude",
    "codex": "codex",
    "opencode": "opencode",
    "mixed": "mixed",
}

# ANSI color support (auto-enabled on TTYs; overridable via --color / NO_COLOR / FORCE_COLOR)
ANSI_RESET = "\x1b[0m"
ANSI_BOLD = "\x1b[1m"
ANSI_DIM = "\x1b[90m"
ANSI_RED = "\x1b[1;31m"
ANSI_GREEN = "\x1b[1;32m"
ANSI_YELLOW = "\x1b[1;33m"
ANSI_CYAN = "\x1b[1;36m"

_COLOR_ENABLED: bool = False


def _enable_windows_ansi() -> None:
    if os.name != "nt":
        return
    try:
        kernel32 = ctypes.windll.kernel32
        for handle_id in (-11, -12):
            handle = kernel32.GetStdHandle(handle_id)
            mode = ctypes.c_uint32()
            if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


def configure_color(mode: str = "auto") -> bool:
    global _COLOR_ENABLED
    if mode == "always":
        _enable_windows_ansi()
        _COLOR_ENABLED = True
    elif mode == "never" or os.environ.get("NO_COLOR") is not None:
        _COLOR_ENABLED = False
    else:
        _enable_windows_ansi()
        _COLOR_ENABLED = bool(os.environ.get("FORCE_COLOR")) or bool(sys.stdout.isatty())
    return _COLOR_ENABLED


def paint(text: str, color: str) -> str:
    if not _COLOR_ENABLED or not color:
        return text
    return f"{color}{text}{ANSI_RESET}"


def color_for_status(status: str) -> str:
    key = status.strip().lower()
    if key in ("done", "approve", "approved", "ok", "pass", "passed"):
        return ANSI_GREEN
    if key in ("in_progress", "in_review", "attempting", "reviewing", "running", "ready"):
        return ANSI_CYAN
    if key in ("failed", "request_changes", "retry", "retrying", "warning"):
        return ANSI_YELLOW
    if key in ("blocked", "dep-blocked", "error", "timeout"):
        return ANSI_RED
    if key in ("pending",):
        return ANSI_DIM
    return ""


def format_status_badge(label: str, width: int = 0) -> str:
    padded = f"{label:<{width}}" if width > 0 else label
    return paint(padded, color_for_status(label))


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def format_duration(seconds: float) -> str:
    secs = max(0.0, float(seconds))
    if secs < 60.0:
        return f"{secs:.1f}s"
    total_int = int(round(secs))
    hours, rem = divmod(total_int, 3600)
    minutes, sec = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h {minutes:02d}m {sec:02d}s"
    return f"{minutes}m {sec:02d}s"


def task_elapsed_seconds(task: dict[str, Any]) -> float:
    stored = task.get("total_duration_sec")
    if isinstance(stored, (int, float)) and stored > 0:
        return float(stored)
    total = 0.0
    for entry in task.get("history") or []:
        for role in ("implementor", "reviewer"):
            r = entry.get(role) or {}
            d = r.get("duration_sec")
            if isinstance(d, (int, float)):
                total += float(d)
    return total


def load_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp_path, path)


def normalize_runner_name(name: str) -> str:
    key = name.strip().lower()
    if key not in RUNNER_ALIASES:
        valid = ", ".join(sorted(RUNNER_ALIASES))
        raise ValueError(f"Unknown runner '{name}'. Valid choices: {valid}")
    return RUNNER_ALIASES[key]


@dataclasses.dataclass
class WorkspacePaths:
    repo_root: Path
    state_dir: Path
    queue_path: Path
    backlog_path: Path
    models_path: Path
    runs_dir: Path


def resolve_workspace_paths(
    repo: Path | None = None,
    state_dir: Path | None = None,
    queue: Path | None = None,
    backlog: Path | None = None,
    models: Path | None = None,
    runs_dir: Path | None = None,
) -> WorkspacePaths:
    repo_root = (repo or Path.cwd()).resolve()
    if state_dir is not None:
        resolved_state = state_dir if state_dir.is_absolute() else (repo_root / state_dir)
    else:
        dot_omcl = repo_root / ".omcl"
        legacy_orch = repo_root / "orchestrator"
        if (dot_omcl / "queue.json").exists():
            resolved_state = dot_omcl
        elif (legacy_orch / "queue.json").exists():
            resolved_state = legacy_orch
        else:
            resolved_state = dot_omcl
    resolved_state = resolved_state.resolve()

    q_path = (queue if queue is not None else resolved_state / "queue.json").resolve()
    b_path = (backlog if backlog is not None else resolved_state / "backlog.json").resolve()
    if models is not None:
        m_path = models.resolve()
    elif (resolved_state / "models.json").exists():
        m_path = (resolved_state / "models.json").resolve()
    else:
        m_path = DEFAULT_MODELS_TEMPLATE.resolve()
    r_dir = (runs_dir if runs_dir is not None else resolved_state / "runs").resolve()

    return WorkspacePaths(
        repo_root=repo_root,
        state_dir=resolved_state,
        queue_path=q_path,
        backlog_path=b_path,
        models_path=m_path,
        runs_dir=r_dir,
    )


@dataclasses.dataclass
class ResolvedModel:
    runner: str
    executable: str
    tier: str
    model: str
    effort: str | None = None
    config_overrides: list[str] = dataclasses.field(default_factory=list)


def resolve_model(
    models_cfg: dict[str, Any],
    runner_choice: str,
    tier: str,
    smart_override: str | None = None,
    competent_override: str | None = None,
) -> ResolvedModel:
    runner_norm = normalize_runner_name(runner_choice)
    if tier not in ("smart", "competent"):
        raise ValueError(f"Unknown model tier '{tier}'; expected 'smart' or 'competent'.")

    if runner_norm == "mixed":
        mixed = models_cfg.get("mixed_defaults", {}).get(tier)
        if not mixed:
            raise ValueError(f"models.json missing mixed_defaults.{tier}")
        actual_runner = normalize_runner_name(mixed["runner"])
        runner_cfg = models_cfg["runners"][actual_runner]
        tier_cfg = runner_cfg.get("tiers", {}).get(tier) or {}
        model = mixed.get("model") or tier_cfg.get("model")
    else:
        actual_runner = runner_norm
        runner_cfg = models_cfg["runners"][actual_runner]
        tier_cfg = runner_cfg.get("tiers", {}).get(tier)
        if tier_cfg is None:
            tier_cfg = {}
            model = None
        else:
            model = tier_cfg.get("model")

    if tier == "smart" and smart_override:
        model = smart_override
    elif tier == "competent" and competent_override:
        model = competent_override

    if not model:
        raise ValueError(
            f"Runner '{actual_runner}' has no '{tier}' tier model configured in models.json "
            f"(use --runner mixed or pass --{tier}-model)."
        )

    return ResolvedModel(
        runner=actual_runner,
        executable=runner_cfg.get("executable", actual_runner),
        tier=tier,
        model=model,
        effort=tier_cfg.get("effort"),
        config_overrides=list(tier_cfg.get("config_overrides", [])),
    )


def build_cli_command(
    resolved: ResolvedModel,
    models_cfg: dict[str, Any],
    role: str,
    schema_path: Path,
    repo_root: Path,
    yolo: bool = False,
    codex_last_msg_path: Path | None = None,
    prompt_text: str | None = None,
    prompt_path: Path | None = None,
) -> list[str]:
    """Build exact non-interactive CLI invocation for agy, claude, codex, or opencode."""
    if role not in ("implementor", "reviewer"):
        raise ValueError(f"Invalid role: {role}")

    runner_cfg = models_cfg["runners"][resolved.runner]
    extra_args = list(runner_cfg.get("extra_args", [])) + list(runner_cfg.get(f"{role}_extra_args", []))

    if resolved.runner == "agy":
        mode_key = f"{role}_mode"
        mode = runner_cfg.get(mode_key, "auto")
        cmd = [
            resolved.executable,
            "--model",
            resolved.model,
            "--mode",
            mode,
            "--output-format",
            "json",
            "--json-schema",
            str(schema_path),
        ]
        if resolved.effort:
            cmd.extend(["--effort", resolved.effort])
        if yolo:
            cmd.append("--dangerously-skip-permissions")
        cmd.extend(extra_args)
        if prompt_text is None:
            agy_prompt = "<prompt>"
        elif len(prompt_text) > 16000 and prompt_path is not None:
            agy_prompt = (
                f"Read and strictly follow all instructions in {prompt_path}. "
                "Return only the required final JSON object matching the schema."
            )
        else:
            agy_prompt = prompt_text
        cmd.append(f"--print={agy_prompt}")
        return cmd

    if resolved.runner == "claude":
        perm_key = f"{role}_permission_mode"
        perm_mode = runner_cfg.get(perm_key, "auto")
        schema_obj = load_json(schema_path)
        schema_obj.pop("$schema", None)  # Claude's Ajv validator rejects draft 2020-12 $schema URI
        schema_inline = json.dumps(schema_obj, separators=(",", ":"))
        cmd = [
            resolved.executable,
            "-p",
            "--model",
            resolved.model,
            "--output-format",
            "json",
            "--json-schema",
            schema_inline,
            "--permission-mode",
            perm_mode,
        ]
        if resolved.effort:
            cmd.extend(["--effort", resolved.effort])
        if yolo:
            cmd.append("--dangerously-skip-permissions")
        cmd.extend(extra_args)
        return cmd

    if resolved.runner == "codex":
        sandbox_key = f"{role}_sandbox"
        sandbox = runner_cfg.get(sandbox_key, "workspace-write")
        cmd = [
            resolved.executable,
            "exec",
            "-C",
            str(repo_root),
            "-m",
            resolved.model,
            "--output-schema",
            str(schema_path),
            "--color",
            "never",
        ]
        if codex_last_msg_path is not None:
            cmd.extend(["-o", str(codex_last_msg_path)])
        if yolo:
            cmd.append("--dangerously-bypass-approvals-and-sandbox")
        elif sandbox == "workspace-write":
            # --approve-for-me implies workspace-write and conflicts with --sandbox
            cmd.append("--approve-for-me")
        else:
            cmd.extend(["--sandbox", sandbox])
        for override in resolved.config_overrides:
            cmd.extend(["-c", override])
        cmd.extend(extra_args)
        cmd.append("-")
        return cmd

    if resolved.runner == "opencode":
        cmd = [
            resolved.executable,
            "run",
            "--model",
            resolved.model,
        ]
        # A private server keeps the agent session inside omcl's process tree, so
        # stopping omcl (or a timeout) ends it. Attached to the shared background
        # service, the session would keep running after omcl exits.
        if "--standalone" not in extra_args and "--server" not in extra_args:
            cmd.append("--standalone")
        if yolo and "--auto" not in extra_args:
            cmd.append("--auto")
        cmd.extend(extra_args)
        return cmd

    raise ValueError(f"Unsupported runner '{resolved.runner}'")


def build_subprocess_env(queue_data: dict[str, Any]) -> dict[str, str]:
    child_env = os.environ.copy()
    env_cfg = queue_data.get("environment") or {}
    for key, val in (env_cfg.get("env") or {}).items():
        child_env[str(key)] = str(val)

    path_entries = [str(p) for p in (env_cfg.get("path_prepend") or []) if str(p).strip()]
    if path_entries:
        sep = os.pathsep
        current_path = child_env.get("PATH", "")
        existing_lower = {p.lower() for p in current_path.split(sep) if p}
        to_prepend = [p for p in path_entries if Path(p).is_dir() and p.lower() not in existing_lower]
        if to_prepend:
            child_env["PATH"] = sep.join(to_prepend) + (sep + current_path if current_path else "")
    return child_env


def _unwrap_candidate(obj: Any, required_keys: set[str], depth: int = 0) -> dict[str, Any] | None:
    if depth > 6:
        return None
    if isinstance(obj, dict):
        if required_keys.issubset(obj.keys()):
            return obj
        for wrapper_key in (
            "structured_output",
            "result",
            "response",
            "output",
            "final_response",
            "text",
            "content",
            "message",
            "data",
        ):
            if wrapper_key in obj:
                found = _unwrap_candidate(obj[wrapper_key], required_keys, depth + 1)
                if found is not None:
                    return found
        return None
    if isinstance(obj, str):
        text = obj.strip()
        if not text:
            return None
        try:
            parsed = json.loads(text)
            found = _unwrap_candidate(parsed, required_keys, depth + 1)
            if found is not None:
                return found
        except json.JSONDecodeError:
            pass
        return _scan_text_for_json(text, required_keys)
    if isinstance(obj, list):
        for item in reversed(obj):
            found = _unwrap_candidate(item, required_keys, depth + 1)
            if found is not None:
                return found
    return None


def _scan_text_for_json(text: str, required_keys: set[str]) -> dict[str, Any] | None:
    fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    for block in reversed(fenced):
        try:
            parsed = json.loads(block)
            found = _unwrap_candidate(parsed, required_keys)
            if found is not None:
                return found
        except json.JSONDecodeError:
            continue

    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            parsed = json.loads(stripped)
            found = _unwrap_candidate(parsed, required_keys)
            if found is not None:
                return found
        except json.JSONDecodeError:
            continue

    decoder = json.JSONDecoder()
    candidates: list[dict[str, Any]] = []
    idx = 0
    while idx < len(text):
        brace = text.find("{", idx)
        if brace == -1:
            break
        try:
            parsed, end = decoder.raw_decode(text, brace)
            found = _unwrap_candidate(parsed, required_keys)
            if found is not None:
                candidates.append(found)
            idx = end
        except json.JSONDecodeError:
            idx = brace + 1
    return candidates[-1] if candidates else None


def extract_structured_json(raw_text: str, required_keys: set[str]) -> dict[str, Any] | None:
    if not raw_text or not raw_text.strip():
        return None
    return _unwrap_candidate(raw_text, required_keys)


def validate_implementor_payload(payload: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    status = payload.get("status")
    if status not in ("DONE", "FAILED", "BLOCKED"):
        errors.append(f"Invalid implementor status: {status!r}")
    if not isinstance(payload.get("summary"), str):
        errors.append("Missing or non-string 'summary'")
    if status == "BLOCKED" and not payload.get("blocked_reason"):
        errors.append("status=='BLOCKED' requires non-empty 'blocked_reason'")
    return errors


def validate_reviewer_payload(payload: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    verdict = payload.get("verdict")
    if verdict not in ("APPROVE", "REQUEST_CHANGES", "BLOCKED"):
        errors.append(f"Invalid reviewer verdict: {verdict!r}")
    if not isinstance(payload.get("summary"), str):
        errors.append("Missing or non-string 'summary'")
    if verdict == "BLOCKED" and not payload.get("blocked_reason"):
        errors.append("verdict=='BLOCKED' requires non-empty 'blocked_reason'")
    return errors


def git_capture(repo_root: Path, args: list[str], timeout: int = 30) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def format_previous_attempts(task: dict[str, Any]) -> str:
    history = task.get("history") or []
    if not history:
        return "None (this is attempt 1)."
    lines: list[str] = []
    for entry in history:
        if entry.get("event"):
            lines.append(f"### Facilitator Event ({entry.get('timestamp', '')}): {entry.get('event')}")
            if entry.get("note"):
                lines.append(f"- Note: {entry['note']}")
            if entry.get("reason"):
                lines.append(f"- Reason: {entry['reason']}")
            continue
        att = entry.get("attempt")
        lines.append(f"### Attempt {att} ({entry.get('started_at', '')})")
        impl = entry.get("implementor") or {}
        if impl:
            lines.append(f"- Implementor ({impl.get('runner')}/{impl.get('model')}): status={impl.get('status')}")
            if impl.get("summary"):
                lines.append(f"  Summary: {impl['summary']}")
            if impl.get("error"):
                lines.append(f"  Error: {impl['error']}")
        failed = [r for r in entry.get("verification") or [] if not r.get("passed")]
        if failed:
            lines.append("- Supervisor-run verification FAILED (run by OMCL after the implementor finished):")
            lines.append(format_verification(failed, with_output=True))
        rev = entry.get("reviewer") or {}
        if rev:
            lines.append(f"- Reviewer ({rev.get('runner')}/{rev.get('model')}): verdict={rev.get('verdict')}")
            if rev.get("summary"):
                lines.append(f"  Summary: {rev['summary']}")
            for issue in rev.get("issues") or []:
                lines.append(
                    f"  - [{issue.get('severity', 'major')}] {issue.get('file', '?')}: "
                    f"{issue.get('description', '')} -> Fix: {issue.get('required_fix', '')}"
                )
            for chk in rev.get("acceptance_checks") or []:
                if not chk.get("passed"):
                    lines.append(f"  - FAILED criterion: {chk.get('criterion')} ({chk.get('evidence', '')})")
            if rev.get("error"):
                lines.append(f"  Error: {rev['error']}")
    return "\n".join(lines)


def _format_project_context(queue_data: dict[str, Any]) -> str:
    ctx = queue_data.get("context") or queue_data.get("locked_decisions") or {}
    if not ctx:
        return "- (none specified)"
    return "\n".join(f"- **{k}**: {v}" for k, v in ctx.items())


# An agent's stray `find /` once ran for hours after its session ended, pinning a core.
BOUNDED_COMMANDS_RULE = (
    "**Keep every command bounded and clean up after yourself.** Search only inside the repository or a specific known "
    "directory: never `find /`, `find C:/`, `dir /s` on a drive root, or any other recursive search of the whole "
    "filesystem (to find a log or build output, look in the paths the code or task names). Give anything that could run "
    "long a timeout, and before you return, stop every process you started (servers, browsers, harnesses, background "
    "jobs) so nothing outlives your session."
)


def build_implementor_prompt(
    queue_data: dict[str, Any],
    task: dict[str, Any],
    attempt: int,
    max_attempts: int,
    queue_rel_path: str = ".omcl/queue.json",
    timeout_sec: int | None = None,
) -> str:
    criteria_md = "\n".join(f"- {c}" for c in task["acceptance_criteria"])
    cmds_md = "\n".join(f"- `{c}`" for c in task["verification_commands"])
    files_md = "\n".join(f"- `{f}`" for f in (task.get("target_files") or ["(unspecified)"]))
    context_md = _format_project_context(queue_data)
    prev_md = format_previous_attempts(task)
    extra_rules = queue_data.get("implementor_rules") or []
    extra_rules_md = ""
    if extra_rules:
        extra_rules_md = "\n" + "\n".join(f"{idx + 6}. {rule}" for idx, rule in enumerate(extra_rules))
    schema_text = IMPLEMENTOR_SCHEMA_PATH.read_text(encoding="utf-8")
    budget_md = ""
    if timeout_sec:
        minutes = max(1, int(timeout_sec) // 60)
        reserve = min(10, max(1, minutes // 10))
        budget_md = (
            f" **Your time budget is wall-clock: {minutes} minutes for this attempt.** Check the clock "
            f"(for example `date`) when you start and again whenever you are unsure how much is left. Ending "
            f"early with criteria unmet fails the attempt, so keep implementing and verifying until every "
            f"acceptance criterion is met or about {reserve} minute(s) remain; never stop to hand off, or report "
            f"the budget as spent, while time remains."
        )

    return f"""You are the **Implementor Agent** for repository `{queue_data.get('project', 'project')}`.

## Project Context & Locked Decisions
{context_md}

## Task Assignment: {task['id']} — {task['title']}
- **Phase**: {task['phase']}
- **Attempt**: {attempt} of {max_attempts}
- **Dependencies already completed**: {', '.join(task.get('depends_on') or []) or 'None'}

### Specification
{task['description']}

### Expected Target Files / Areas
{files_md}

### Acceptance Criteria (ALL must be satisfied)
{criteria_md}

### Required Verification Commands
{cmds_md}

### Previous Attempts & Reviewer Feedback
{prev_md}

## Implementor Rules
1. Implement the feature cleanly in the repository, staying strictly focused on this task's scope.
2. Run all required verification commands and fix any build warnings, test failures, or regressions before finishing.
3. Do NOT modify `{queue_rel_path}` or commit to git (OMCL handles queue state and optional commits).
4. If you encounter an unresolvable external blocker (missing required tool/credential/network asset or contradictory spec) that cannot be fixed by retrying, return `"status": "BLOCKED"` with a clear `"blocked_reason"`.
5. {BOUNDED_COMMANDS_RULE}{budget_md}
6. Your FINAL response MUST be a single valid JSON object matching the schema below (no extra commentary outside JSON).{extra_rules_md}

```json
{schema_text.strip()}
```
"""


def build_reviewer_prompt(
    queue_data: dict[str, Any],
    task: dict[str, Any],
    attempt: int,
    max_attempts: int,
    impl_result: dict[str, Any],
    git_status_text: str,
    git_diff_stat: str,
    verification: list[dict[str, Any]] | None = None,
) -> str:
    criteria_md = "\n".join(f"- {c}" for c in task["acceptance_criteria"])
    cmds_md = "\n".join(f"- `{c}`" for c in task["verification_commands"])
    context_md = _format_project_context(queue_data)
    extra_rules = queue_data.get("reviewer_rules") or []
    extra_rules_md = ""
    if extra_rules:
        extra_rules_md = "\n" + "\n".join(f"{idx + 8}. {rule}" for idx, rule in enumerate(extra_rules))
    schema_text = REVIEWER_SCHEMA_PATH.read_text(encoding="utf-8")
    verification_md = ""
    if verification is not None:
        verification_md = (
            "\n### Supervisor-Run Verification (OMCL ran these itself after the implementor finished; "
            "they all passed, do not rely on the implementor's own claims instead)\n"
            + format_verification(verification, with_output=False)
            + "\n"
        )

    return f"""You are the **Independent Reviewer Agent** for repository `{queue_data.get('project', 'project')}`.

## Project Context & Locked Decisions
{context_md}

## Task Under Review: {task['id']} — {task['title']}
- **Phase**: {task['phase']}
- **Attempt**: {attempt} of {max_attempts}

### Specification
{task['description']}

### Acceptance Criteria (verify EVERY item with concrete evidence)
{criteria_md}

### Verification Commands
{cmds_md}
{verification_md}
### Implementor Report
```json
{json.dumps(impl_result, indent=2)}
```

### Current Working Tree Snapshot
`git status --short`:
```
{git_status_text or '(clean / git unavailable)'}
```

`git diff --stat`:
```
{git_diff_stat or '(no diff stat)'}
```

## Reviewer Rules
1. **DO NOT edit, fix, or modify any tracked source files.** Your role is strictly independent review and verification.
2. Inspect the actual changed files and `git diff` directly; check correctness, security, edge cases, and adherence to every acceptance criterion.
3. Run the verification commands (or confirm objective test/build output directly).
4. Return `"verdict": "APPROVE"` ONLY if every acceptance criterion is genuinely met and verification passes with zero critical/major issues.
5. Return `"verdict": "REQUEST_CHANGES"` with concrete, actionable `issues` (`file`, `description`, `required_fix`) if any criterion is missed or any defect remains.
6. Return `"verdict": "BLOCKED"` ONLY if an external/environmental/spec blocker makes completion impossible.
7. {BOUNDED_COMMANDS_RULE}
8. Your FINAL response MUST be a single valid JSON object matching the schema below (no extra commentary outside JSON).{extra_rules_md}

```json
{schema_text.strip()}
```

Return a JSON instance with actual values, not the schema. The top level is ONE review object with exactly the keys `verdict`, `summary`, `acceptance_checks`, `issues` and `blocked_reason`. Never return a single acceptance check (`criterion`/`passed`/`evidence`) or a single issue on its own: they go inside the arrays.
"""


def run_process_tree(
    cmd: list[str] | str,
    cwd: Path,
    env: dict[str, str],
    stdin_text: str | None,
    stdin_path: Path | None,
    stdout_path: Path,
    stderr_path: Path,
    timeout_sec: float,
) -> tuple[str, str, int]:
    """Run cmd and return (stdout, stderr, exit_code); raise subprocess.TimeoutExpired on timeout.

    On Windows the whole process tree runs in a kill-on-close Job Object, so a timeout also ends the shells,
    servers and browsers the agent started. Elsewhere subprocess.run kills only the direct child.
    """
    if os.name == "nt":
        for path in (stdout_path, stderr_path):
            path.unlink(missing_ok=True)
        resolved_cmd = cmd if isinstance(cmd, str) else [shutil.which(cmd[0]) or cmd[0], *cmd[1:]]
        result = winjob.run_tree(
            resolved_cmd,
            cwd=cwd,
            stdin_path=stdin_path,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            timeout_sec=timeout_sec,
            env=env,
        )
        out = stdout_path.read_text(encoding="utf-8", errors="replace")
        err = stderr_path.read_text(encoding="utf-8", errors="replace")
        if result["reason"] == "timeout":
            raise subprocess.TimeoutExpired(cmd, timeout_sec, output=out, stderr=err)
        return out, err, int(result["exit_code"])
    proc = subprocess.run(
        cmd,
        input=stdin_text,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_sec,
        check=False,
    )
    return proc.stdout or "", proc.stderr or "", proc.returncode


VERIFY_TAIL_CHARS = 3000


def run_verification_commands(
    commands: list[str],
    repo_root: Path,
    env: dict[str, str],
    attempt_dir: Path,
    timeout_sec: float,
) -> list[dict[str, Any]]:
    """Run each task verification command through the shell, outside the agents' control.

    The implementor's own report of what passed is not evidence; this is what the repository does when the
    commands are run after the implementor has exited.
    """
    attempt_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []
    for index, command in enumerate(commands, start=1):
        out_path = attempt_dir / f"verify_{index}_stdout.log"
        err_path = attempt_dir / f"verify_{index}_stderr.log"
        shell: list[str] | str = (
            f'"{os.environ.get("COMSPEC", "cmd.exe")}" /d /s /c "{command}"' if os.name == "nt" else ["sh", "-c", command]
        )
        started = dt.datetime.now(dt.timezone.utc)
        timed_out = False
        try:
            out, err, code = run_process_tree(shell, repo_root, env, None, None, out_path, err_path, timeout_sec)
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            code = 124
            out = exc.output if isinstance(exc.output, str) else ""
            err = exc.stderr if isinstance(exc.stderr, str) else ""
        except OSError as exc:
            code, out, err = 126, "", f"Could not start verification command: {exc}"
        out_path.write_text(out, encoding="utf-8")
        err_path.write_text(err + ("\nTIMEOUT after %ss\n" % timeout_sec if timed_out else ""), encoding="utf-8")
        tail = (out + ("\n" if out and err else "") + err)[-VERIFY_TAIL_CHARS:]
        results.append(
            {
                "command": command,
                "exit_code": code,
                "passed": code == 0,
                "timed_out": timed_out,
                "duration_sec": round((dt.datetime.now(dt.timezone.utc) - started).total_seconds(), 2),
                "output_tail": tail,
                "log": str(out_path),
            }
        )
    return results


def format_verification(results: list[dict[str, Any]], with_output: bool) -> str:
    lines: list[str] = []
    for r in results:
        state = "PASSED" if r["passed"] else ("TIMED OUT" if r.get("timed_out") else f"FAILED (exit {r['exit_code']})")
        lines.append(f"- `{r['command']}`: {state} in {r['duration_sec']}s")
        if with_output and not r["passed"] and r.get("output_tail"):
            lines.append("  ```\n  " + r["output_tail"].strip().replace("\n", "\n  ") + "\n  ```")
    return "\n".join(lines) or "(no verification commands)"


@dataclasses.dataclass
class AgentInvocationResult:
    ok: bool
    exit_code: int
    parsed: dict[str, Any] | None
    stdout: str
    stderr: str
    error: str | None
    command: list[str]
    duration_sec: float


AgentExecutor = Callable[
    [ResolvedModel, dict[str, Any], dict[str, Any], str, str, Path, Path, Path, int, bool],
    AgentInvocationResult,
]


def default_agent_executor(
    resolved: ResolvedModel,
    models_cfg: dict[str, Any],
    queue_data: dict[str, Any],
    role: str,
    prompt: str,
    schema_path: Path,
    repo_root: Path,
    attempt_dir: Path,
    timeout_sec: int,
    yolo: bool,
) -> AgentInvocationResult:
    attempt_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = attempt_dir / f"{role}_prompt.md"
    stdout_path = attempt_dir / f"{role}_stdout.log"
    stderr_path = attempt_dir / f"{role}_stderr.log"
    result_path = attempt_dir / f"{role}_result.json"
    codex_last_msg_path = (attempt_dir / f"{role}_codex_last.json") if resolved.runner == "codex" else None

    prompt_path.write_text(prompt, encoding="utf-8")

    cmd = build_cli_command(
        resolved=resolved,
        models_cfg=models_cfg,
        role=role,
        schema_path=schema_path,
        repo_root=repo_root,
        yolo=yolo,
        codex_last_msg_path=codex_last_msg_path,
        prompt_text=prompt,
        prompt_path=prompt_path,
    )

    if shutil.which(resolved.executable) is None:
        err = f"Executable '{resolved.executable}' not found on PATH."
        stderr_path.write_text(err + "\n", encoding="utf-8")
        return AgentInvocationResult(
            ok=False,
            exit_code=127,
            parsed=None,
            stdout="",
            stderr=err,
            error=err,
            command=cmd,
            duration_sec=0.0,
        )

    child_env = build_subprocess_env(queue_data)
    stdin_payload = None if resolved.runner == "agy" else prompt
    started = dt.datetime.now(dt.timezone.utc)
    try:
        stdout_text, stderr_text, exit_code = run_process_tree(
            cmd,
            repo_root,
            child_env,
            stdin_payload,
            None if stdin_payload is None else prompt_path,
            stdout_path,
            stderr_path,
            timeout_sec,
        )
        duration = (dt.datetime.now(dt.timezone.utc) - started).total_seconds()
    except subprocess.TimeoutExpired as exc:
        duration = (dt.datetime.now(dt.timezone.utc) - started).total_seconds()
        stdout_text = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        stderr_text = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
        stdout_path.write_text(stdout_text, encoding="utf-8")
        stderr_path.write_text(stderr_text + f"\nTIMEOUT after {timeout_sec}s\n", encoding="utf-8")
        return AgentInvocationResult(
            ok=False,
            exit_code=124,
            parsed=None,
            stdout=stdout_text,
            stderr=stderr_text,
            error=f"{role} timed out after {timeout_sec}s",
            command=cmd,
            duration_sec=duration,
        )
    except OSError as exc:
        duration = (dt.datetime.now(dt.timezone.utc) - started).total_seconds()
        err = f"OS error invoking {resolved.executable}: {exc}"
        stderr_path.write_text(err + "\n", encoding="utf-8")
        return AgentInvocationResult(
            ok=False,
            exit_code=126,
            parsed=None,
            stdout="",
            stderr=err,
            error=err,
            command=cmd,
            duration_sec=duration,
        )

    stdout_path.write_text(stdout_text, encoding="utf-8")
    stderr_path.write_text(stderr_text, encoding="utf-8")

    required_keys = {"status", "summary"} if role == "implementor" else {"verdict", "summary"}
    raw_for_parse = stdout_text
    if codex_last_msg_path is not None and codex_last_msg_path.exists():
        last_msg = codex_last_msg_path.read_text(encoding="utf-8", errors="replace").strip()
        if last_msg:
            raw_for_parse = last_msg

    parsed = extract_structured_json(raw_for_parse, required_keys)
    if parsed is None and raw_for_parse is not stdout_text:
        parsed = extract_structured_json(stdout_text, required_keys)

    if parsed is not None:
        result_path.write_text(json.dumps(parsed, indent=2) + "\n", encoding="utf-8")

    if exit_code != 0 and parsed is None:
        return AgentInvocationResult(
            ok=False,
            exit_code=exit_code,
            parsed=None,
            stdout=stdout_text,
            stderr=stderr_text,
            error=f"{resolved.executable} exited with code {exit_code} and no valid JSON result (see {stderr_path}).",
            command=cmd,
            duration_sec=duration,
        )

    if parsed is None:
        return AgentInvocationResult(
            ok=False,
            exit_code=exit_code,
            parsed=None,
            stdout=stdout_text,
            stderr=stderr_text,
            error=f"Could not extract structured JSON result from {role} output (see {stdout_path}).",
            command=cmd,
            duration_sec=duration,
        )

    val_errors = validate_implementor_payload(parsed) if role == "implementor" else validate_reviewer_payload(parsed)
    if val_errors:
        return AgentInvocationResult(
            ok=False,
            exit_code=exit_code,
            parsed=parsed,
            stdout=stdout_text,
            stderr=stderr_text,
            error=f"Schema validation failed for {role}: {'; '.join(val_errors)}",
            command=cmd,
            duration_sec=duration,
        )

    return AgentInvocationResult(
        ok=True,
        exit_code=exit_code,
        parsed=parsed,
        stdout=stdout_text,
        stderr=stderr_text,
        error=None,
        command=cmd,
        duration_sec=duration,
    )


def validate_queue(queue_data: dict[str, Any], models_cfg: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    tasks = queue_data.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        return ["queue.json must contain a non-empty 'tasks' list."]

    by_id: dict[str, dict[str, Any]] = {}
    valid_statuses = {"pending", "in_progress", "in_review", "done", "blocked"}
    valid_tiers = set(models_cfg.get("tiers", {}).keys())

    for idx, task in enumerate(tasks):
        tid = task.get("id")
        if not tid or not isinstance(tid, str):
            errors.append(f"Task at index {idx} missing string 'id'.")
            continue
        if tid in by_id:
            errors.append(f"Duplicate task id '{tid}'.")
        by_id[tid] = task

        for field in ("title", "phase", "description", "acceptance_criteria", "verification_commands"):
            if not task.get(field):
                errors.append(f"{tid}: missing required non-empty field '{field}'.")

        if task.get("status") not in valid_statuses:
            errors.append(f"{tid}: invalid status '{task.get('status')}'.")

        recs = task.get("model_recommendations") or {}
        for role in ("implementor", "reviewer"):
            tier = recs.get(role)
            if tier not in valid_tiers:
                errors.append(f"{tid}: invalid {role} tier '{tier}' (valid: {sorted(valid_tiers)}).")

        max_att = task.get("max_attempts", 3)
        if not isinstance(max_att, int) or max_att < 1:
            errors.append(f"{tid}: max_attempts must be a positive integer.")
        # Bookkeeping fields may be omitted (run defaults them), but not malformed.
        attempts = task.get("attempts", 0)
        if not isinstance(attempts, int) or isinstance(attempts, bool) or attempts < 0:
            errors.append(f"{tid}: attempts must be a non-negative integer.")
        if not isinstance(task.get("history", []), list):
            errors.append(f"{tid}: history must be a list.")

    color: dict[str, int] = {}

    def dfs(node_id: str, trail: list[str]) -> None:
        color[node_id] = 1
        for dep in by_id[node_id].get("depends_on") or []:
            if dep not in by_id:
                errors.append(f"{node_id}: depends_on unknown task '{dep}'.")
                continue
            state = color.get(dep, 0)
            if state == 1:
                cycle = " -> ".join(trail + [dep])
                errors.append(f"Dependency cycle detected: {cycle}")
            elif state == 0:
                dfs(dep, trail + [dep])
        color[node_id] = 2

    for tid in by_id:
        if color.get(tid, 0) == 0:
            dfs(tid, [tid])

    return errors


def task_dependency_state(task: dict[str, Any], by_id: dict[str, dict[str, Any]]) -> tuple[bool, list[str], list[str]]:
    waiting: list[str] = []
    blocked: list[str] = []
    for dep_id in task.get("depends_on") or []:
        dep = by_id.get(dep_id)
        if not dep:
            blocked.append(f"{dep_id}(missing)")
        elif dep["status"] == "blocked":
            blocked.append(dep_id)
        elif dep["status"] != "done":
            waiting.append(dep_id)
    return (not waiting and not blocked), waiting, blocked


def print_queue_snapshot(queue_data: dict[str, Any], header: str | None = None) -> None:
    tasks = queue_data["tasks"]
    by_id = {t["id"]: t for t in tasks}
    counts = {"done": 0, "ready": 0, "pending": 0, "active": 0, "blocked": 0}
    parts: list[str] = []
    for t in tasks:
        st = t["status"]
        ready, _, blocked_deps = task_dependency_state(t, by_id)
        if st == "done":
            counts["done"] += 1
            lbl = "done"
        elif st == "blocked":
            counts["blocked"] += 1
            lbl = "blocked"
        elif st in ("in_progress", "in_review"):
            counts["active"] += 1
            lbl = st
        elif st == "pending" and blocked_deps:
            counts["pending"] += 1
            lbl = "dep-blocked"
        elif st == "pending" and ready:
            counts["ready"] += 1
            counts["pending"] += 1
            lbl = "ready"
        else:
            counts["pending"] += 1
            lbl = "pending"
        parts.append(f"{t['id']}={format_status_badge(lbl)}")

    prefix = f"{paint(header, ANSI_BOLD)} " if header else ""
    done_txt = f"done={counts['done']}/{len(tasks)}"
    active_txt = f"active={counts['active']}"
    ready_txt = f"ready={counts['ready']}"
    blocked_txt = f"blocked={counts['blocked']}"
    summary = (
        f"{paint(done_txt, ANSI_GREEN)} "
        f"{paint(active_txt, ANSI_CYAN)} "
        f"{paint(ready_txt, ANSI_CYAN)} "
        f"{paint(blocked_txt, ANSI_RED if counts['blocked'] else ANSI_DIM)}"
    )
    print(f"{prefix}[QUEUE {summary}] " + "  ".join(parts))


def find_next_runnable_task(queue_data: dict[str, Any], target_task_id: str | None = None) -> dict[str, Any] | None:
    tasks = queue_data["tasks"]
    by_id = {t["id"]: t for t in tasks}

    if target_task_id is not None:
        task = by_id.get(target_task_id)
        if task is None:
            raise ValueError(f"Task '{target_task_id}' not found in queue.")
        if task["status"] != "pending":
            raise ValueError(f"Task '{target_task_id}' has status '{task['status']}' (must be 'pending').")
        ready, waiting, blocked = task_dependency_state(task, by_id)
        if not ready:
            raise ValueError(f"Task '{target_task_id}' is not ready (waiting={waiting}, blocked_deps={blocked}).")
        return task

    for task in tasks:
        if task["status"] != "pending":
            continue
        ready, _, _ = task_dependency_state(task, by_id)
        if ready:
            return task
    return None


def _auto_commit_task(repo_root: Path, task: dict[str, Any]) -> None:
    msg = f"feat({task['id']}): {task['title']}"
    subprocess.run(["git", "-C", str(repo_root), "add", "-A"], check=False)
    res = subprocess.run(
        ["git", "-C", str(repo_root), "commit", "-m", msg],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode == 0:
        print(f"  {paint('[GIT]', ANSI_GREEN)} Committed: {msg}")
    else:
        print(f"  {paint('[GIT]', ANSI_YELLOW)} Auto-commit skipped/failed: {(res.stderr or res.stdout).strip()}")


def run_single_task(
    paths: WorkspacePaths,
    models_cfg: dict[str, Any],
    task_id: str,
    impl_runner: str,
    rev_runner: str,
    smart_override: str | None = None,
    competent_override: str | None = None,
    timeout_sec: int = 1800,
    yolo: bool = False,
    dry_run: bool = False,
    auto_commit: bool = False,
    executor: AgentExecutor = default_agent_executor,
    verify_gate: bool = False,
    verify_timeout_sec: int = 1800,
) -> str:
    queue_data = load_json(paths.queue_path)
    by_id = {t["id"]: t for t in queue_data["tasks"]}
    task = by_id[task_id]

    impl_tier = task["model_recommendations"]["implementor"]
    rev_tier = task["model_recommendations"]["reviewer"]
    impl_model = resolve_model(models_cfg, impl_runner, impl_tier, smart_override, competent_override)
    rev_model = resolve_model(models_cfg, rev_runner, rev_tier, smart_override, competent_override)

    max_attempts = int(task.get("max_attempts", queue_data.get("defaults", {}).get("max_attempts", 3)))
    try:
        queue_rel = str(paths.queue_path.relative_to(paths.repo_root))
    except ValueError:
        queue_rel = str(paths.queue_path)

    banner = f"=== Task {task['id']}: {task['title']} ==="
    print(f"\n{paint(banner, ANSI_BOLD)}")
    print(f"  Implementor: {impl_model.runner} / {impl_model.model} (tier={impl_tier})")
    print(f"  Reviewer:    {rev_model.runner} / {rev_model.model} (tier={rev_tier})")
    print(f"  Attempts:    {task.get('attempts', 0)}/{max_attempts}")

    if dry_run:
        impl_cmd = build_cli_command(impl_model, models_cfg, "implementor", IMPLEMENTOR_SCHEMA_PATH, paths.repo_root, yolo)
        rev_cmd = build_cli_command(rev_model, models_cfg, "reviewer", REVIEWER_SCHEMA_PATH, paths.repo_root, yolo)
        print(f"  [DRY-RUN] Implementor cmd: {' '.join(impl_cmd)}")
        print(f"  [DRY-RUN] Reviewer cmd:    {' '.join(rev_cmd)}")
        return "dry_run"

    task_started = dt.datetime.now(dt.timezone.utc)

    def _record_task_elapsed() -> str:
        run_secs = (dt.datetime.now(dt.timezone.utc) - task_started).total_seconds()
        prev_total = task_elapsed_seconds(task) if task.get("total_duration_sec") else 0.0
        total_secs = round(prev_total + run_secs, 2)
        task["total_duration_sec"] = total_secs
        return format_duration(total_secs)

    # A hand-written queue entry may omit the bookkeeping fields.
    task.setdefault("attempts", 0)
    task.setdefault("history", [])

    while task["attempts"] < max_attempts:
        attempt_num = int(task["attempts"]) + 1
        task["attempts"] = attempt_num
        task["status"] = "in_progress"
        task["blocked_reason"] = None
        atomic_write_json(paths.queue_path, queue_data)

        attempt_dir = paths.runs_dir / task["id"] / f"attempt_{attempt_num}"
        attempt_record: dict[str, Any] = {
            "attempt": attempt_num,
            "started_at": utc_now_iso(),
            "finished_at": None,
            "log_dir": str(attempt_dir),
            "implementor": None,
            "reviewer": None,
        }

        print(
            f"\n{paint(f'[ATTEMPT {attempt_num}/{max_attempts}]', ANSI_CYAN)} "
            f"{task['id']} -> Implementor ({impl_model.runner}/{impl_model.model})"
        )
        print_queue_snapshot(queue_data)
        impl_prompt = build_implementor_prompt(queue_data, task, attempt_num, max_attempts, queue_rel, timeout_sec)
        impl_res = executor(
            impl_model,
            models_cfg,
            queue_data,
            "implementor",
            impl_prompt,
            IMPLEMENTOR_SCHEMA_PATH,
            paths.repo_root,
            attempt_dir,
            timeout_sec,
            yolo,
        )

        impl_parsed = impl_res.parsed or {}
        attempt_record["implementor"] = {
            "runner": impl_model.runner,
            "model": impl_model.model,
            "tier": impl_tier,
            "exit_code": impl_res.exit_code,
            "duration_sec": round(impl_res.duration_sec, 2),
            "status": impl_parsed.get("status", "ERROR"),
            "summary": impl_parsed.get("summary", ""),
            "files_changed": impl_parsed.get("files_changed", []),
            "checks_run": impl_parsed.get("checks_run", []),
            "blocked_reason": impl_parsed.get("blocked_reason"),
            "error": impl_res.error,
        }

        if not impl_res.ok or impl_parsed.get("status") == "FAILED":
            reason = impl_res.error or impl_parsed.get("summary") or "Implementor reported FAILED"
            print(
                f"  {paint('[FAILED]', ANSI_YELLOW)} {task['id']} implementor "
                f"(attempt {attempt_num}/{max_attempts}, {format_duration(impl_res.duration_sec)}): {reason}"
            )
            attempt_record["finished_at"] = utc_now_iso()
            task.setdefault("history", []).append(attempt_record)
            if attempt_num >= max_attempts:
                total_str = _record_task_elapsed()
                task["status"] = "blocked"
                task["blocked_reason"] = f"Implementor failed after {max_attempts} attempts: {reason}"
                atomic_write_json(paths.queue_path, queue_data)
                print(f"  {paint('[BLOCKED]', ANSI_RED)} {task['id']} (task total {total_str}): {task['blocked_reason']}")
                print_queue_snapshot(queue_data)
                return "blocked"
            task["status"] = "pending"
            atomic_write_json(paths.queue_path, queue_data)
            print_queue_snapshot(queue_data)
            continue

        if impl_parsed.get("status") == "BLOCKED":
            reason = impl_parsed.get("blocked_reason") or impl_parsed.get("summary") or "Blocked by implementor"
            attempt_record["finished_at"] = utc_now_iso()
            task.setdefault("history", []).append(attempt_record)
            total_str = _record_task_elapsed()
            task["status"] = "blocked"
            task["blocked_reason"] = f"Implementor blocked (attempt {attempt_num}): {reason}"
            atomic_write_json(paths.queue_path, queue_data)
            print(f"  {paint('[BLOCKED]', ANSI_RED)} {task['id']} (task total {total_str}): {task['blocked_reason']}")
            print_queue_snapshot(queue_data)
            return "blocked"

        print(
            f"  {paint('[IMPL DONE]', ANSI_GREEN)} {task['id']} ({format_duration(impl_res.duration_sec)}): "
            f"{impl_parsed.get('summary', '')}"
        )
        verification: list[dict[str, Any]] | None = None
        if verify_gate:
            print(f"  {paint('[VERIFY]', ANSI_CYAN)} {task['id']}: running {len(task['verification_commands'])} verification command(s)")
            verification = run_verification_commands(
                task["verification_commands"],
                paths.repo_root,
                build_subprocess_env(queue_data),
                attempt_dir,
                verify_timeout_sec,
            )
            attempt_record["verification"] = verification
            failed_checks = [r for r in verification if not r["passed"]]
            if failed_checks:
                reason = "Verification failed: " + "; ".join(
                    f"`{r['command']}` " + ("timed out" if r["timed_out"] else f"exit {r['exit_code']}") for r in failed_checks
                )
                print(f"  {paint('[VERIFY FAILED]', ANSI_YELLOW)} {task['id']} (attempt {attempt_num}/{max_attempts}): {reason}")
                attempt_record["finished_at"] = utc_now_iso()
                task.setdefault("history", []).append(attempt_record)
                if attempt_num >= max_attempts:
                    total_str = _record_task_elapsed()
                    task["status"] = "blocked"
                    task["blocked_reason"] = f"Failed verification after {max_attempts} attempts: {reason}"
                    atomic_write_json(paths.queue_path, queue_data)
                    print(f"  {paint('[BLOCKED]', ANSI_RED)} {task['id']} (task total {total_str}): {task['blocked_reason']}")
                    print_queue_snapshot(queue_data)
                    return "blocked"
                task["status"] = "pending"
                atomic_write_json(paths.queue_path, queue_data)
                print_queue_snapshot(queue_data)
                continue

        task["status"] = "in_review"
        atomic_write_json(paths.queue_path, queue_data)

        git_status_before = git_capture(paths.repo_root, ["status", "--short"])
        git_diff_stat = git_capture(paths.repo_root, ["diff", "--stat"])

        print(
            f"{paint(f'[REVIEW {attempt_num}/{max_attempts}]', ANSI_CYAN)} "
            f"{task['id']} -> Reviewer ({rev_model.runner}/{rev_model.model})"
        )
        print_queue_snapshot(queue_data)
        rev_prompt = build_reviewer_prompt(
            queue_data, task, attempt_num, max_attempts, impl_parsed, git_status_before, git_diff_stat, verification
        )
        def _review() -> AgentInvocationResult:
            return executor(
                rev_model,
                models_cfg,
                queue_data,
                "reviewer",
                rev_prompt,
                REVIEWER_SCHEMA_PATH,
                paths.repo_root,
                attempt_dir,
                timeout_sec,
                yolo,
            )

        rev_res = _review()
        # A reviewer that ran but returned no usable JSON (e.g. Claude's structured-output retries ran out) said
        # nothing about the change, so it gets one more try before the attempt is spent.  Timeouts (124) and
        # launch failures (126) are not retried.
        if not rev_res.ok and rev_res.parsed is None and rev_res.exit_code not in (124, 126):
            print(f"  {paint('[REVIEW RETRY]', ANSI_YELLOW)} {task['id']}: reviewer returned no valid result ({rev_res.error}); retrying the review once")
            for name in ("reviewer_stdout.log", "reviewer_stderr.log"):
                log_file = attempt_dir / name
                if log_file.exists():
                    log_file.replace(attempt_dir / name.replace(".log", ".first-try.log"))
            attempt_record["reviewer_retry_error"] = rev_res.error
            rev_res = _review()

        rev_parsed = rev_res.parsed or {}
        attempt_record["reviewer"] = {
            "runner": rev_model.runner,
            "model": rev_model.model,
            "tier": rev_tier,
            "exit_code": rev_res.exit_code,
            "duration_sec": round(rev_res.duration_sec, 2),
            "verdict": rev_parsed.get("verdict", "ERROR"),
            "summary": rev_parsed.get("summary", ""),
            "acceptance_checks": rev_parsed.get("acceptance_checks", []),
            "issues": rev_parsed.get("issues", []),
            "blocked_reason": rev_parsed.get("blocked_reason"),
            "error": rev_res.error,
        }
        attempt_record["finished_at"] = utc_now_iso()
        task.setdefault("history", []).append(attempt_record)

        if rev_res.ok and rev_parsed.get("verdict") == "APPROVE":
            total_str = _record_task_elapsed()
            task["status"] = "done"
            task["blocked_reason"] = None
            atomic_write_json(paths.queue_path, queue_data)
            print(
                f"  {paint('[DONE / APPROVED]', ANSI_GREEN)} {task['id']} on attempt "
                f"{attempt_num}/{max_attempts} (review {format_duration(rev_res.duration_sec)}, "
                f"task total {total_str}): {rev_parsed.get('summary', '')}"
            )
            if auto_commit:
                _auto_commit_task(paths.repo_root, task)
            print_queue_snapshot(queue_data)
            return "done"

        if rev_res.ok and rev_parsed.get("verdict") == "BLOCKED":
            reason = rev_parsed.get("blocked_reason") or rev_parsed.get("summary") or "Blocked by reviewer"
            total_str = _record_task_elapsed()
            task["status"] = "blocked"
            task["blocked_reason"] = f"Reviewer blocked (attempt {attempt_num}): {reason}"
            atomic_write_json(paths.queue_path, queue_data)
            print(f"  {paint('[BLOCKED]', ANSI_RED)} {task['id']} (task total {total_str}): {task['blocked_reason']}")
            print_queue_snapshot(queue_data)
            return "blocked"

        reason = rev_res.error or rev_parsed.get("summary") or "Reviewer requested changes"
        issue_count = len(rev_parsed.get("issues") or [])
        print(
            f"  {paint('[REQUEST_CHANGES]', ANSI_YELLOW)} {task['id']} rejected attempt "
            f"{attempt_num}/{max_attempts} (review {format_duration(rev_res.duration_sec)}, "
            f"{issue_count} issue(s)): {reason}"
        )
        if attempt_num >= max_attempts:
            total_str = _record_task_elapsed()
            task["status"] = "blocked"
            task["blocked_reason"] = f"Failed review after {max_attempts} attempts: {reason}"
            atomic_write_json(paths.queue_path, queue_data)
            print(f"  {paint('[BLOCKED]', ANSI_RED)} {task['id']} (task total {total_str}): {task['blocked_reason']}")
            print_queue_snapshot(queue_data)
            return "blocked"

        task["status"] = "pending"
        atomic_write_json(paths.queue_path, queue_data)
        print_queue_snapshot(queue_data)

    task["status"] = "blocked"
    task["blocked_reason"] = task.get("blocked_reason") or f"Reached max_attempts ({max_attempts})"
    atomic_write_json(paths.queue_path, queue_data)
    print_queue_snapshot(queue_data)
    return "blocked"


def cmd_init(args: argparse.Namespace, paths: WorkspacePaths) -> int:
    target_dir = paths.state_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    project_name = args.project or paths.repo_root.name

    files_written: list[str] = []

    models_dest = target_dir / "models.json"
    if not models_dest.exists() or args.force:
        shutil.copyfile(DEFAULT_MODELS_TEMPLATE, models_dest)
        files_written.append(str(models_dest))

    queue_dest = target_dir / "queue.json"
    if not queue_dest.exists() or args.force:
        q = load_json(DEFAULT_QUEUE_TEMPLATE)
        q["project"] = project_name
        atomic_write_json(queue_dest, q)
        files_written.append(str(queue_dest))

    backlog_dest = target_dir / "backlog.json"
    if not backlog_dest.exists() or args.force:
        b = load_json(DEFAULT_BACKLOG_TEMPLATE)
        b["project"] = project_name
        atomic_write_json(backlog_dest, b)
        files_written.append(str(backlog_dest))

    gitignore_dest = target_dir / ".gitignore"
    if not gitignore_dest.exists() or args.force:
        gitignore_dest.write_text("runs/\n__pycache__/\n*.tmp\nrun.lock\n", encoding="utf-8", newline="\n")
        files_written.append(str(gitignore_dest))

    print(f"{paint('[INIT]', ANSI_GREEN)} Initialized OMCL workspace for '{project_name}' in {target_dir}")
    for f in files_written:
        print(f"  created: {f}")
    if not files_written:
        print("  (all files already existed; pass --force to overwrite)")
    return 0


def cmd_status(paths: WorkspacePaths) -> int:
    queue_data = load_json(paths.queue_path)
    tasks = queue_data["tasks"]
    by_id = {t["id"]: t for t in tasks}

    counts = {"done": 0, "pending": 0, "in_progress": 0, "in_review": 0, "blocked": 0}
    ready_count = 0

    print(f"Project: {queue_data.get('project')}  ({len(tasks)} tasks)  [{paths.queue_path}]\n")
    header = f"{'ID':<7} {'STATUS':<11} {'ATT':<5} {'TIME':<9} {'IMPL':<9} {'REV':<9} {'DEPS':<16} TITLE"
    print(header)
    print("-" * len(header) + "-" * 40)

    for task in tasks:
        st = task["status"]
        counts[st] = counts.get(st, 0) + 1
        ready, _, blocked_deps = task_dependency_state(task, by_id)
        if st == "pending" and ready:
            ready_count += 1
        status_label = st
        if st == "pending" and blocked_deps:
            status_label = "dep-blocked"
        elif st == "pending" and ready:
            status_label = "ready"

        att = f"{task.get('attempts', 0)}/{task.get('max_attempts', 3)}"
        elapsed_secs = task_elapsed_seconds(task)
        time_str = format_duration(elapsed_secs) if elapsed_secs > 0 else "-"
        recs = task.get("model_recommendations", {})
        deps_str = ",".join(task.get("depends_on") or []) or "-"
        print(
            f"{task['id']:<7} {format_status_badge(status_label, 11)} {att:<5} {time_str:<9} "
            f"{recs.get('implementor', '?'):<9} {recs.get('reviewer', '?'):<9} "
            f"{deps_str:<16} {task['title']}"
        )
        if st == "blocked" and task.get("blocked_reason"):
            print(f"        {paint('-> BLOCKED:', ANSI_RED)} {task['blocked_reason']}")

    done_s = f"done={counts['done']}"
    ready_s = f"ready={ready_count}"
    pending_s = f"pending={counts['pending']}"
    active_s = f"active={counts['in_progress'] + counts['in_review']}"
    blocked_s = f"blocked={counts['blocked']}"
    print(
        f"\nSummary: "
        f"{paint(done_s, ANSI_GREEN)}  "
        f"{paint(ready_s, ANSI_CYAN)}  "
        f"{paint(pending_s, ANSI_DIM)}  "
        f"{paint(active_s, ANSI_CYAN)}  "
        f"{paint(blocked_s, ANSI_RED if counts['blocked'] else ANSI_DIM)}"
    )
    return 0


def cmd_backlog(paths: WorkspacePaths) -> int:
    if not paths.backlog_path.exists():
        print(f"No backlog file at {paths.backlog_path}")
        return 0
    data = load_json(paths.backlog_path)
    tasks = data.get("tasks") or []
    print(f"Backlog: {data.get('project')}  ({len(tasks)} tasks)  [{paths.backlog_path}]\n")
    header = f"{'ID':<7} {'IMPL':<9} {'REV':<9} {'DEPS':<16} TITLE"
    print(header)
    print("-" * len(header) + "-" * 40)
    for task in tasks:
        recs = task.get("model_recommendations", {})
        deps_str = ",".join(task.get("depends_on") or []) or "-"
        print(
            f"{task['id']:<7} {recs.get('implementor', '?'):<9} {recs.get('reviewer', '?'):<9} "
            f"{deps_str:<16} {task['title']}"
        )
    return 0


def cmd_promote(args: argparse.Namespace, paths: WorkspacePaths) -> int:
    if not paths.backlog_path.exists():
        print(f"Backlog file not found: {paths.backlog_path}", file=sys.stderr)
        return 1
    if not args.phase and not args.task:
        print("Specify --phase (prefix, e.g. 'Phase 2' or 'P2') or --task <ID>.", file=sys.stderr)
        return 1

    queue_data = load_json(paths.queue_path)
    backlog_data = load_json(paths.backlog_path)
    models_cfg = load_json(paths.models_path)

    existing_ids = {t["id"] for t in queue_data["tasks"]}
    promoted: list[dict[str, Any]] = []
    remaining: list[dict[str, Any]] = []

    for task in backlog_data.get("tasks") or []:
        match = False
        if args.task and task["id"] == args.task:
            match = True
        elif args.phase and (
            task["phase"].lower().startswith(args.phase.lower())
            or task["id"].lower().startswith(args.phase.lower())
        ):
            match = True

        if match:
            if task["id"] in existing_ids:
                print(f"Skipping {task['id']}: already in queue.json", file=sys.stderr)
                continue
            promoted.append(task)
            existing_ids.add(task["id"])
        else:
            remaining.append(task)

    if not promoted:
        print("No matching backlog tasks found to promote.", file=sys.stderr)
        return 1

    candidate_queue = dict(queue_data)
    candidate_queue["tasks"] = list(queue_data["tasks"]) + promoted
    errors = validate_queue(candidate_queue, models_cfg)
    if errors:
        print("Cannot promote: resulting queue failed validation:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    backlog_data["tasks"] = remaining
    atomic_write_json(paths.queue_path, candidate_queue)
    atomic_write_json(paths.backlog_path, backlog_data)
    print(f"{paint('[PROMOTED]', ANSI_GREEN)} {len(promoted)} task(s): {', '.join(t['id'] for t in promoted)}")
    return 0


def cmd_validate(paths: WorkspacePaths) -> int:
    queue_data = load_json(paths.queue_path)
    models_cfg = load_json(paths.models_path)
    errors = validate_queue(queue_data, models_cfg)
    if errors:
        print(paint("Queue validation FAILED:", ANSI_RED), file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1
    print(paint(f"OK: {len(queue_data['tasks'])} tasks validated cleanly (DAG acyclic, all tiers & fields valid).", ANSI_GREEN))
    return 0


def cmd_next(args: argparse.Namespace, paths: WorkspacePaths) -> int:
    queue_data = load_json(paths.queue_path)
    models_cfg = load_json(paths.models_path)
    task = find_next_runnable_task(queue_data, args.task)
    if task is None:
        blocked_ids = [t["id"] for t in queue_data["tasks"] if t["status"] == "blocked"]
        if blocked_ids:
            print(f"{paint('No runnable tasks.', ANSI_RED)} Blocked: {', '.join(blocked_ids)}")
        else:
            print(paint("No runnable tasks (queue complete).", ANSI_GREEN))
        return 0

    impl_runner = args.implementor_runner or args.runner
    rev_runner = args.reviewer_runner or args.runner
    impl_model = resolve_model(
        models_cfg, impl_runner, task["model_recommendations"]["implementor"], args.smart_model, args.competent_model
    )
    rev_model = resolve_model(
        models_cfg, rev_runner, task["model_recommendations"]["reviewer"], args.smart_model, args.competent_model
    )
    impl_cmd = build_cli_command(impl_model, models_cfg, "implementor", IMPLEMENTOR_SCHEMA_PATH, paths.repo_root, args.yolo)
    rev_cmd = build_cli_command(rev_model, models_cfg, "reviewer", REVIEWER_SCHEMA_PATH, paths.repo_root, args.yolo)

    print(f"Next runnable task: {paint(task['id'], ANSI_CYAN)} — {task['title']}")
    print(f"  Phase:       {task['phase']}")
    print(f"  Implementor: {impl_model.runner} / {impl_model.model} (tier={impl_model.tier})")
    print(f"    Command:   {' '.join(impl_cmd)}")
    print(f"  Reviewer:    {rev_model.runner} / {rev_model.model} (tier={rev_model.tier})")
    print(f"    Command:   {' '.join(rev_cmd)}")
    return 0


def cmd_run(args: argparse.Namespace, paths: WorkspacePaths) -> int:
    models_cfg = load_json(paths.models_path)
    queue_data = load_json(paths.queue_path)
    errors = validate_queue(queue_data, models_cfg)
    if errors:
        print(paint("Refusing to run invalid queue:", ANSI_RED), file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    impl_runner = args.implementor_runner or args.runner
    rev_runner = args.reviewer_runner or args.runner

    loop_started = dt.datetime.now(dt.timezone.utc)
    executed = 0
    while True:
        queue_data = load_json(paths.queue_path)
        try:
            task = find_next_runnable_task(queue_data, args.task)
        except ValueError as exc:
            print(f"{paint('Error:', ANSI_RED)} {exc}", file=sys.stderr)
            return 1

        if task is None:
            blocked_ids = [t["id"] for t in queue_data["tasks"] if t["status"] == "blocked"]
            if blocked_ids:
                print(
                    f"\n{paint('No runnable tasks in queue.', ANSI_RED)} "
                    f"Blocked task(s): {', '.join(blocked_ids)}.\n"
                    "Run 'omcl status' to inspect or 'omcl unblock <ID> --reset-attempts' to retry."
                )
                return 2
            print(f"\n{paint('No more runnable tasks in queue (all tasks complete).', ANSI_GREEN)}")
            break

        outcome = run_single_task(
            paths=paths,
            models_cfg=models_cfg,
            task_id=task["id"],
            impl_runner=impl_runner,
            rev_runner=rev_runner,
            smart_override=args.smart_model,
            competent_override=args.competent_model,
            timeout_sec=args.timeout,
            yolo=args.yolo,
            dry_run=args.dry_run,
            auto_commit=args.auto_commit,
            verify_gate=args.verify_gate or bool((queue_data.get("defaults") or {}).get("verify_gate")),
            verify_timeout_sec=args.verify_timeout,
        )
        executed += 1

        if args.dry_run or args.task or not args.loop:
            break
        if args.max_tasks and executed >= args.max_tasks:
            print(f"\nReached --max-tasks={args.max_tasks}.")
            break
        if outcome == "blocked" and not args.continue_on_blocked:
            loop_elapsed = format_duration((dt.datetime.now(dt.timezone.utc) - loop_started).total_seconds())
            print(
                f"\n{paint('Stopping loop because a task became blocked', ANSI_RED)} "
                f"({executed} task(s) attempted in {loop_elapsed}; use --continue-on-blocked to keep going)."
            )
            return 2

    if executed > 0 and not args.dry_run:
        loop_elapsed = format_duration((dt.datetime.now(dt.timezone.utc) - loop_started).total_seconds())
        print(f"\n{paint('Run complete:', ANSI_GREEN)} {executed} task(s) processed in {loop_elapsed}.")
    return 0


def cmd_unblock(args: argparse.Namespace, paths: WorkspacePaths) -> int:
    queue_data = load_json(paths.queue_path)
    by_id = {t["id"]: t for t in queue_data["tasks"]}
    task = by_id.get(args.task_id)
    if not task:
        print(f"Task '{args.task_id}' not found.", file=sys.stderr)
        return 1
    task["status"] = "pending"
    task["blocked_reason"] = None
    if args.reset_attempts:
        task["attempts"] = 0
    if args.note:
        task.setdefault("history", []).append(
            {
                "event": "facilitator_unblock",
                "timestamp": utc_now_iso(),
                "note": args.note,
                "reset_attempts": bool(args.reset_attempts),
            }
        )
    atomic_write_json(paths.queue_path, queue_data)
    print(
        f"{paint('[UNBLOCKED]', ANSI_CYAN)} {args.task_id} -> pending "
        f"(attempts={task['attempts']}/{task.get('max_attempts', 3)})."
    )
    return 0


def cmd_block(args: argparse.Namespace, paths: WorkspacePaths) -> int:
    queue_data = load_json(paths.queue_path)
    by_id = {t["id"]: t for t in queue_data["tasks"]}
    task = by_id.get(args.task_id)
    if not task:
        print(f"Task '{args.task_id}' not found.", file=sys.stderr)
        return 1
    task["status"] = "blocked"
    task["blocked_reason"] = args.reason
    task.setdefault("history", []).append(
        {"event": "facilitator_block", "timestamp": utc_now_iso(), "reason": args.reason}
    )
    atomic_write_json(paths.queue_path, queue_data)
    print(f"{paint('[BLOCKED]', ANSI_RED)} {args.task_id}: {args.reason}")
    return 0


def cmd_reset(args: argparse.Namespace, paths: WorkspacePaths) -> int:
    queue_data = load_json(paths.queue_path)
    by_id = {t["id"]: t for t in queue_data["tasks"]}
    task = by_id.get(args.task_id)
    if not task:
        print(f"Task '{args.task_id}' not found.", file=sys.stderr)
        return 1
    task["status"] = "pending"
    task["attempts"] = 0
    task["blocked_reason"] = None
    if args.clear_history:
        task["history"] = []
        task["total_duration_sec"] = 0.0
    atomic_write_json(paths.queue_path, queue_data)
    print(f"{paint('[RESET]', ANSI_CYAN)} {args.task_id} -> pending (attempts=0).")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="omcl",
        description="OMCL — Orchestrated Maker-Checker Loop for agy/agv, claude, codex, and opencode.",
    )
    parser.add_argument("--repo", type=Path, default=None, help="Target git repository root (default: current directory)")
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=None,
        help="Directory holding queue.json/backlog.json/models.json (default: <repo>/.omcl or <repo>/orchestrator)",
    )
    parser.add_argument("--queue", type=Path, default=None, help="Explicit path to queue.json")
    parser.add_argument("--backlog", type=Path, default=None, help="Explicit path to backlog.json")
    parser.add_argument("--models", type=Path, default=None, help="Explicit path to models.json")
    parser.add_argument("--runs-dir", type=Path, default=None, help="Explicit directory for per-attempt logs")
    parser.add_argument(
        "--color",
        default="auto",
        choices=("auto", "always", "never"),
        help="ANSI color output mode (default: auto)",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Scaffold .omcl/ (queue.json, backlog.json, models.json) in a repository")
    p_init.add_argument("--project", default=None, help="Project name (default: repo directory name)")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing template files")

    sub.add_parser("status", help="Show active queue status table and summary")
    sub.add_parser("backlog", help="Show tasks held in backlog.json")
    sub.add_parser("validate", help="Validate queue.json DAG and models.json")

    p_promote = sub.add_parser("promote", help="Promote tasks from backlog.json into queue.json")
    p_promote.add_argument("--phase", default=None, help="Phase or ID prefix to promote (e.g. 'Phase 2' or 'P2')")
    p_promote.add_argument("--task", default=None, help="Single task ID to promote")

    def add_runner_args(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--runner",
            default="agy",
            choices=sorted(RUNNER_ALIASES.keys()),
            help="CLI runner: agy (alias agv), claude, codex, opencode, or mixed (default: agy)",
        )
        p.add_argument(
            "--implementor-runner",
            default=None,
            choices=sorted(RUNNER_ALIASES.keys()),
            help="Override runner for implementor role",
        )
        p.add_argument(
            "--reviewer-runner",
            default=None,
            choices=sorted(RUNNER_ALIASES.keys()),
            help="Override runner for reviewer role (enables cross-CLI review)",
        )
        p.add_argument("--smart-model", default=None, help="Override exact model name for 'smart' tier")
        p.add_argument("--competent-model", default=None, help="Override exact model name for 'competent' tier")
        p.add_argument("--task", default=None, help="Specific task ID to run/inspect")
        p.add_argument("--yolo", action="store_true", help="Pass unattended permission-bypass flags to the CLI")

    p_next = sub.add_parser("next", help="Preview the next runnable task and CLI commands")
    add_runner_args(p_next)

    p_run = sub.add_parser("run", help="Run one task or loop through the ready queue")
    add_runner_args(p_run)
    p_run.add_argument("--loop", action="store_true", help="Keep running ready tasks until none remain")
    p_run.add_argument("--max-tasks", type=int, default=0, help="Max tasks to run in --loop mode (0=unlimited)")
    p_run.add_argument(
        "--continue-on-blocked",
        action="store_true",
        help="Keep looping over other ready tasks if a task becomes blocked (default: stop immediately on blocked)",
    )
    p_run.add_argument("--timeout", type=int, default=1800, help="Per-agent timeout in seconds (default: 1800)")
    p_run.add_argument("--dry-run", action="store_true", help="Print commands without executing agents")
    p_run.add_argument(
        "--verify-gate",
        action="store_true",
        help="Run each task's verification_commands in the shell after the implementor finishes; a failure "
        "spends the attempt without a review (also enabled by defaults.verify_gate in queue.json)",
    )
    p_run.add_argument(
        "--verify-timeout", type=int, default=1800, help="Per verification command timeout in seconds (default: 1800)"
    )
    p_run.add_argument(
        "--auto-commit",
        action="store_true",
        help="Automatically git add -A && git commit when a task is approved",
    )

    p_unblock = sub.add_parser("unblock", help="Unblock a blocked task back to pending")
    p_unblock.add_argument("task_id", help="Task ID")
    p_unblock.add_argument("--reset-attempts", action="store_true", help="Reset attempts counter back to 0")
    p_unblock.add_argument("--note", default="", help="Facilitator note recorded in task history")

    p_block = sub.add_parser("block", help="Manually mark a task as blocked")
    p_block.add_argument("task_id", help="Task ID")
    p_block.add_argument("--reason", required=True, help="Why the task is blocked")

    p_reset = sub.add_parser("reset", help="Reset a task to pending with 0 attempts")
    p_reset.add_argument("task_id", help="Task ID")
    p_reset.add_argument("--clear-history", action="store_true", help="Also clear attempt history")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    configure_color(args.color)

    paths = resolve_workspace_paths(
        repo=args.repo,
        state_dir=args.state_dir,
        queue=args.queue,
        backlog=args.backlog,
        models=args.models,
        runs_dir=args.runs_dir,
    )

    mutates_queue = args.command in ("promote", "unblock", "block", "reset") or (
        args.command == "run" and not args.dry_run
    )
    if mutates_queue:
        try:
            with Lease(paths.state_dir / LEASE_NAME, f"omcl {args.command}"):
                return dispatch(args, paths, parser)
        except LeaseHeld as exc:
            print(f"{paint('Queue is in use:', ANSI_RED)} {exc}", file=sys.stderr)
            return 3
    return dispatch(args, paths, parser)


def dispatch(args: argparse.Namespace, paths: WorkspacePaths, parser: argparse.ArgumentParser) -> int:
    if args.command == "init":
        return cmd_init(args, paths)
    if args.command == "status":
        return cmd_status(paths)
    if args.command == "backlog":
        return cmd_backlog(paths)
    if args.command == "promote":
        return cmd_promote(args, paths)
    if args.command == "validate":
        return cmd_validate(paths)
    if args.command == "next":
        return cmd_next(args, paths)
    if args.command == "run":
        return cmd_run(args, paths)
    if args.command == "unblock":
        return cmd_unblock(args, paths)
    if args.command == "block":
        return cmd_block(args, paths)
    if args.command == "reset":
        return cmd_reset(args, paths)

    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
