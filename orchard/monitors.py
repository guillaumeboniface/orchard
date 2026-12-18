"""Always-on periodic monitors: check engine, dedup/cooldown gates, and agent escalation."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from orchard.agents import (
    AgentError,
    kill_tmux_session,
    lookup_agy_conversation_id,
    orchard_cli_command,
    spawn_agent_tmux,
    tmux_session_exists,
)
from orchard.broker import PoolBroker
from orchard.config import MonitorConfig, OrchardConfig
from orchard.lifecycle import archive_task, purge_active_task
from orchard.reaper import _capture_pane_text, classify_pane
from orchard.tasks import (
    STATUS_DONE,
    STATUS_RUNNING,
    STATUS_STOPPED,
    TaskRecord,
    TaskStore,
    sanitize_slug,
)
from orchard.worktree import WorktreeError, create_ephemeral_worktree

MON_STATUS_IDLE = "idle"
MON_STATUS_OK = "ok"
MON_STATUS_RUNNING = "running"
MON_STATUS_ALERT = "alert"
MON_STATUS_SPAWNED = "spawned"
MON_STATUS_WOKEN = "woken"
MON_STATUS_ERROR = "error"
MON_STATUS_PAUSED = "paused"

MAX_SEEN_IDS = 500
ONE_DAY_SECONDS = 86400.0
DEPENDABOT_SETTLE_SECONDS = 20 * 60.0
PERSISTENT_WAKE_SETTLE_SECONDS = 15.0
PASTE_ENTER_DELAY_SECONDS = 0.2
WORKFLOW_LOG_TAIL_LINES = 80
_SHELL_COMMANDS = frozenset({"bash", "sh", "zsh", "fish", "dash"})
_PENDING_CHECK_STATUSES = frozenset({"QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "REQUESTED"})
_PENDING_CONTEXT_STATES = frozenset({"PENDING", "EXPECTED"})

DEFAULT_MEMORY_TEMPLATE = """# Monitor Memory: {name}

Durable triage state for this periodic monitor. Read before each sweep and update at the end.

## Known / Triaged Items
<!-- Format: - [ID] (status: ignored | watching | pr-open | reported) — rationale -->

## Recent Runs
"""


class MonitorError(RuntimeError):
    """Raised on monitor configuration or execution errors."""


@dataclass
class MonitorState:
    name: str
    status: str = MON_STATUS_IDLE
    paused: bool = False
    mode_override: str = ""  # "" -> use config.mode; else "observe" | "active"
    last_run_at: float = 0.0
    next_run_at: float = 0.0
    last_ok_at: float = 0.0
    last_woken_at: float = 0.0
    last_summary: str = ""
    last_error: str = ""
    last_dedup_key: str = ""
    cooldown_until: float = 0.0
    seen_ids: list[str] = field(default_factory=list)
    spawn_timestamps: list[float] = field(default_factory=list)
    active_task_slug: str = ""
    last_spawned_slug: str = ""
    last_outcome: str = ""
    cursor: str = ""
    persistent_session: str = ""
    persistent_conversation_id: str = ""
    tick_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MonitorState:
        return cls(
            name=str(data["name"]),
            status=str(data.get("status", MON_STATUS_IDLE)),
            paused=bool(data.get("paused", False)),
            mode_override=str(data.get("mode_override", "")),
            last_run_at=float(data.get("last_run_at", 0.0)),
            next_run_at=float(data.get("next_run_at", 0.0)),
            last_ok_at=float(data.get("last_ok_at", 0.0)),
            last_woken_at=float(data.get("last_woken_at", 0.0)),
            last_summary=str(data.get("last_summary", "")),
            last_error=str(data.get("last_error", "")),
            last_dedup_key=str(data.get("last_dedup_key", "")),
            cooldown_until=float(data.get("cooldown_until", 0.0)),
            seen_ids=[str(x) for x in data.get("seen_ids", [])][-MAX_SEEN_IDS:],
            spawn_timestamps=[float(x) for x in data.get("spawn_timestamps", [])],
            active_task_slug=str(data.get("active_task_slug", "")),
            last_spawned_slug=str(data.get("last_spawned_slug", "")),
            last_outcome=str(data.get("last_outcome", "")),
            cursor=str(data.get("cursor", "")),
            persistent_session=str(data.get("persistent_session", "")),
            persistent_conversation_id=str(data.get("persistent_conversation_id", "")),
            tick_count=int(data.get("tick_count", 0)),
        )

    def effective_mode(self, mon_cfg: MonitorConfig) -> str:
        return self.mode_override or mon_cfg.mode

    def add_seen_ids(self, ids: list[str]) -> None:
        if not ids:
            return
        existing = set(self.seen_ids)
        for item in ids:
            s = str(item)
            if s and s not in existing:
                self.seen_ids.append(s)
                existing.add(s)
        if len(self.seen_ids) > MAX_SEEN_IDS:
            self.seen_ids = self.seen_ids[-MAX_SEEN_IDS:]

    def prune_spawn_timestamps(self, now: float) -> None:
        cutoff = now - ONE_DAY_SECONDS
        self.spawn_timestamps = [ts for ts in self.spawn_timestamps if ts >= cutoff]


@dataclass
class CheckResult:
    status: str  # "ok" | "alert" | "trigger" | "error"
    summary: str
    dedup_key: str = ""
    slug_hint: str = ""
    prompt: str = ""
    new_seen_ids: list[str] = field(default_factory=list)
    cursor: str = ""
    reset_cooldown: bool = False


class MonitorStore:
    def __init__(self, config: OrchardConfig) -> None:
        self.dir = config.paths.monitors_dir
        self.logs_dir = self.dir / "logs"

    def _path(self, name: str) -> Path:
        return self.dir / f"{name}.json"

    def lock_path(self, name: str) -> Path:
        self.dir.mkdir(parents=True, exist_ok=True)
        return self.dir / f"{name}.lock"

    def log_path(self, name: str) -> Path:
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        return self.logs_dir / f"{name}.log"

    def memory_path(self, name: str, *, create: bool = True) -> Path:
        mem_dir = self.dir / name
        path = mem_dir / "memory.md"
        if create:
            mem_dir.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                path.write_text(DEFAULT_MEMORY_TEMPLATE.format(name=name), encoding="utf-8")
        return path

    def get(self, name: str) -> MonitorState:
        path = self._path(name)
        if not path.exists():
            return MonitorState(name=name)
        try:
            return MonitorState.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
            return MonitorState(name=name)

    def save(self, state: MonitorState) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        path = self._path(state.name)
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(state.to_dict(), fh, indent=2, sort_keys=True)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def append_log(self, name: str, line: str, *, now: float | None = None) -> None:
        ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now or time.time()))
        path = self.log_path(name)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"[{ts}] {line}\n")

    def tail_log(self, name: str, lines: int = 40) -> str:
        path = self.log_path(name)
        if not path.exists():
            return ""
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(content[-lines:])


def monitor_tmux_session_name(config: OrchardConfig, name: str) -> str:
    safe = name.replace(".", "-").replace(":", "-")
    return f"{config.monitor_tmux_prefix}{safe}"


def _normalize_signature_line(text: str) -> str:
    normalized = re.sub(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?", "<ts>", text)
    normalized = re.sub(r"\b[0-9a-f]{7,40}\b", "<sha>", normalized)
    normalized = re.sub(r"/[^\s:]+/", "<path>/", normalized)
    normalized = re.sub(r":\d+(?::\d+)?\b", ":<line>", normalized)
    return " ".join(normalized.split())


def extract_workflow_failure_signature(log_text: str, *, workflow: str = "") -> tuple[str, str]:
    """Extract a concise, stable (error_class, dedup_key) pair from a failed workflow log."""
    wf_tag = sanitize_slug(workflow) if workflow.strip() else "workflow"
    patterns: list[tuple[str, re.Pattern[str]]] = [
        ("gh-error", re.compile(r"##\[error\]\s*([^\r\n]+)", re.IGNORECASE)),
        (
            "exception",
            re.compile(r"\b([A-Za-z_][A-Za-z0-9_.]*(?:Exception|Error)):\s*([^\r\n]+)"),
        ),
        ("test-fail", re.compile(r"\b(FAIL(?:ED)?(?:\s+[^\r\n]+|:\s*[^\r\n]+))")),
        ("fatal", re.compile(r"\bfatal:\s*([^\r\n]+)", re.IGNORECASE)),
        ("error", re.compile(r"\berror(?:\s+[A-Z0-9_-]+)?:\s*([^\r\n]+)", re.IGNORECASE)),
    ]
    for err_class, pat in patterns:
        m = pat.search(log_text)
        if m:
            matched = " ".join(g.strip() for g in m.groups() if g).strip()
            normalized = _normalize_signature_line(matched)
            digest = hashlib.sha256(f"{wf_tag}:{err_class}:{normalized}".encode()).hexdigest()[:10]
            return err_class, f"{wf_tag}:{err_class}:{digest}"

    for line in log_text.splitlines():
        stripped = line.strip()
        lower = stripped.lower()
        if any(tok in lower for tok in ("error:", "fatal:", "##[error]", "exception", "fail")):
            normalized = _normalize_signature_line(stripped)
            digest = hashlib.sha256(f"{wf_tag}:generic:{normalized}".encode()).hexdigest()[:10]
            return "generic", f"{wf_tag}:generic:{digest}"

    return "unknown", f"{wf_tag}:unknown"


def _run_gh(args: list[str], *, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    if not shutil.which("gh"):
        raise MonitorError("`gh` CLI is required for GitHub-backed monitors")
    return subprocess.run(
        ["gh", *args],
        text=True,
        capture_output=True,
        timeout=timeout,
    )


def _check_github_workflow(
    config: OrchardConfig,
    mon: MonitorConfig,
    state: MonitorState,
    *,
    now: float,
) -> CheckResult:
    del now
    if not mon.gh_repo.strip():
        return CheckResult(
            status="error",
            summary=f"Monitor {mon.name!r} requires `gh_repo` for github_workflow",
        )
    if not mon.workflow.strip():
        return CheckResult(
            status="error",
            summary=f"Monitor {mon.name!r} requires `workflow` for github_workflow",
        )

    workflow = mon.workflow.strip()
    proc = _run_gh(
        [
            "run",
            "list",
            "--repo",
            mon.gh_repo,
            "--workflow",
            workflow,
            "--branch",
            mon.branch,
            "--limit",
            "10",
            "--json",
            "databaseId,status,conclusion,headSha,displayTitle,url,createdAt",
        ]
    )
    if proc.returncode != 0:
        return CheckResult(
            status="error",
            summary=f"gh run list failed: {proc.stderr.strip() or proc.stdout.strip()}",
        )
    try:
        runs = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError as exc:
        return CheckResult(status="error", summary=f"Invalid JSON from gh run list: {exc}")

    completed = [r for r in runs if r.get("status") == "completed"]
    if not completed:
        return CheckResult(status="ok", summary=f"No completed runs found for {workflow}")

    latest = completed[0]
    run_id = str(latest.get("databaseId", ""))
    conclusion = str(latest.get("conclusion", ""))
    head_sha = str(latest.get("headSha", ""))
    short_sha = head_sha[:7] or "unknown"
    run_url = str(latest.get("url", ""))
    title = str(latest.get("displayTitle", "")).strip()

    if conclusion == "success":
        return CheckResult(
            status="ok",
            summary=f"Latest {mon.branch} {workflow} run green ({short_sha})",
            reset_cooldown=True,
            cursor=run_id,
        )

    if conclusion != "failure":
        return CheckResult(
            status="ok",
            summary=f"Latest {mon.branch} {workflow} run {conclusion} ({short_sha})",
            cursor=run_id,
        )

    if run_id and run_id in state.seen_ids:
        return CheckResult(
            status="alert",
            summary=(
                f"Workflow {workflow} #{run_id} ({short_sha}) still failing (already processed)"
            ),
            cursor=run_id,
        )

    # Check if an open fix PR already exists for a previous failure of this monitor.
    pr_prefix = f"{config.defaults.branch_prefix}/fix-{mon.name}-"
    pr_proc = _run_gh(
        [
            "pr",
            "list",
            "--repo",
            mon.gh_repo,
            "--state",
            "open",
            "--search",
            f"head:{pr_prefix}",
            "--json",
            "number,url,headRefName",
        ]
    )
    if pr_proc.returncode == 0:
        try:
            open_prs = json.loads(pr_proc.stdout or "[]")
        except json.JSONDecodeError:
            open_prs = []
        if open_prs:
            pr = open_prs[0]
            return CheckResult(
                status="alert",
                summary=(
                    f"Workflow {workflow} #{run_id} ({short_sha}) failed; "
                    f"fix PR #{pr.get('number')} already open"
                ),
                new_seen_ids=[run_id] if run_id else [],
                cursor=run_id,
            )

    last_green = next((r for r in completed if r.get("conclusion") == "success"), None)
    last_green_sha = str(last_green.get("headSha", ""))[:7] if last_green else "unknown"

    log_proc = _run_gh(
        ["run", "view", run_id, "--repo", mon.gh_repo, "--log-failed"],
        timeout=45.0,
    )
    log_text = log_proc.stdout if log_proc.returncode == 0 else ""
    err_class, dedup_key = extract_workflow_failure_signature(log_text, workflow=workflow)
    log_tail = "\n".join(log_text.strip().splitlines()[-WORKFLOW_LOG_TAIL_LINES:])

    if mon.prompt.strip():
        prompt = mon.prompt.strip()
        replacements = {
            "{run_id}": run_id,
            "{run_url}": run_url,
            "{workflow}": workflow,
            "{branch}": mon.branch,
            "{sha}": head_sha or short_sha,
            "{log_tail}": log_tail,
            "{signature}": dedup_key,
        }
        for placeholder, value in replacements.items():
            prompt = prompt.replace(placeholder, value)
    else:
        log_section = f"\nFailed log tail:\n```\n{log_tail}\n```\n" if log_tail else ""
        prompt = (
            f"Investigate failed GitHub Actions workflow `{workflow}` on `{mon.branch}`:\n"
            f"- Repository: `{mon.gh_repo}`\n"
            f"- Run ID: `{run_id}` ({run_url})\n"
            f"- Failed commit: `{head_sha}` ({title})\n"
            f"- Last green commit: `{last_green_sha}`\n"
            f"- Failure signature: `{dedup_key}` (`{err_class}`)\n"
            f"{log_section}\n"
            "Instructions:\n"
            f"1. Inspect the failed run logs (`gh run view {run_id} --repo {mon.gh_repo} "
            "--log-failed`) and recent commits since the last green build "
            f"(`git log {last_green_sha}..{short_sha}`).\n"
            "2. Classify the failure before editing code:\n"
            "   - **Transient / infra / flaky failure**: do NOT open a PR. Call "
            '`orchard notify done "No PR warranted: <root cause>"` so orchard can clean up '
            "this task.\n"
            "   - **Clear code / build / test regression**: reproduce locally, fix the root "
            "cause, verify tests/checks pass, commit, push, and open a PR (`gh pr create`). "
            'Call `orchard notify monitoring "<what you\'re waiting on>"` while waiting on CI, '
            "and ensure the PR is green and conflict-free. Once ready, call "
            '`orchard notify ready_for_review "PR #<N> green & ready to merge: <url>"` '
            "and STOP (never auto-merge).\n"
            "   - **Ambiguous / risky / requires a large revert**: pause and ask via "
            "`orchard notify needs_input` with root cause and options."
        )

    return CheckResult(
        status="trigger",
        summary=f"Workflow {workflow} #{run_id} ({short_sha}) failed [{err_class}]",
        dedup_key=dedup_key,
        slug_hint=f"fix-{mon.name}-{short_sha}",
        prompt=prompt,
        new_seen_ids=[run_id] if run_id else [],
        cursor=run_id,
    )


def _check_github_issues(
    config: OrchardConfig,
    mon: MonitorConfig,
    state: MonitorState,
    *,
    now: float,
) -> CheckResult:
    del config, now
    params: dict[str, str] = {"state": "open", "per_page": "100"}
    if mon.labels:
        params["labels"] = ",".join(mon.labels)
    endpoint = f"repos/{mon.gh_repo}/issues?{urlencode(params)}"
    proc = _run_gh(["api", "--paginate", "--slurp", endpoint], timeout=45.0)
    if proc.returncode != 0:
        return CheckResult(
            status="error",
            summary=f"gh api issues failed: {proc.stderr.strip() or proc.stdout.strip()}",
        )
    try:
        pages = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError as exc:
        return CheckResult(status="error", summary=f"Invalid JSON from gh api: {exc}")

    # --slurp returns a list of pages (list[list[dict]]) or a flat list[dict].
    raw_items: list[dict[str, Any]] = []
    for entry in pages:
        if isinstance(entry, list):
            raw_items.extend(entry)
        elif isinstance(entry, dict):
            raw_items.append(entry)

    exclude_labels = {lbl.lower() for lbl in mon.exclude_labels}
    exclude_prefix = mon.exclude_title_prefix.lower()

    eligible: list[dict[str, Any]] = []
    for item in raw_items:
        if "pull_request" in item:
            continue
        item_labels = {str(lbl.get("name", "")).lower() for lbl in item.get("labels", [])}
        if exclude_labels and (item_labels & exclude_labels):
            continue
        title = str(item.get("title", ""))
        if exclude_prefix and title.lower().startswith(exclude_prefix):
            continue
        eligible.append(item)

    if not eligible:
        return CheckResult(
            status="ok",
            summary=f"0 open matching issues ({', '.join(mon.labels) or 'all'})",
            reset_cooldown=True,
        )

    seen = set(state.seen_ids)
    new_items = [item for item in eligible if str(item.get("number", "")) not in seen]
    if not new_items:
        return CheckResult(
            status="ok",
            summary=f"{len(eligible)} open issue(s), all already seen",
        )

    new_nums = [str(item["number"]) for item in new_items if item.get("number") is not None]
    nums_arg = " ".join(f"#{n}" for n in new_nums)
    base_prompt = mon.prompt.strip() or f"Review new issues: {nums_arg}"
    if "{issues}" in base_prompt:
        prompt = base_prompt.replace("{issues}", nums_arg)
    elif base_prompt.startswith("/"):
        prompt = f"{base_prompt} {nums_arg}"
    else:
        prompt = f"{base_prompt}\n\nNew issues: {nums_arg}"

    first_num = new_nums[0] if new_nums else "new"
    slug_hint = f"{mon.name}-{first_num}"
    return CheckResult(
        status="trigger",
        summary=f"{len(new_nums)} new issue(s): {nums_arg} ({len(eligible)} total open)",
        dedup_key=f"{mon.name}:{','.join(sorted(new_nums))}",
        slug_hint=slug_hint,
        prompt=prompt,
        new_seen_ids=new_nums,
        cursor=new_nums[0] if new_nums else "",
    )


def _check_triage(
    config: OrchardConfig,
    mon: MonitorConfig,
    state: MonitorState,
    *,
    now: float,
) -> CheckResult:
    store = MonitorStore(config)
    mem_path = store.memory_path(mon.name)
    ts_str = time.strftime("%Y-%m-%d %H:%M", time.localtime(now))
    base_cmd = mon.prompt.strip() or f"/triage --since {mon.window}"
    repo_name = mon.repo or (config.default_repo_name() if config.repos else "")
    repo_flag = f" --repo {repo_name}" if repo_name else ""
    prompt = (
        f"{base_cmd}\n\n"
        f"Periodic triage sweep ({ts_str}, tick #{state.tick_count + 1}):\n"
        f"- Read `{mem_path}` first so you do NOT rehash already-triaged/ignored issues.\n"
        f"- Compare this sweep against your conversation context and `{mem_path}`.\n"
        f"- Update `{mem_path}` with any new findings, dispositions, or escalations.\n"
        "- If nothing is new or escalating, summarize briefly and stop (no action needed).\n"
        "- For any new P0/P1 bug with a clear code fix, spawn a classic agent via "
        f'`orchard spawn <slug> "..."{repo_flag}` '
        "(never edit files directly in this monitor session)."
    )
    return CheckResult(
        status="trigger",
        summary=f"Scheduled triage sweep ({mon.window})",
        dedup_key=f"{mon.name}:tick-{state.tick_count + 1}",
        slug_hint=mon.name,
        prompt=prompt,
        cursor=str(int(now)),
    )


def _check_scheduled_skill(
    config: OrchardConfig,
    mon: MonitorConfig,
    state: MonitorState,
    *,
    now: float,
) -> CheckResult:
    store = MonitorStore(config)
    mem_path = store.memory_path(mon.name, create=False)
    ts_str = time.strftime("%Y-%m-%d %H:%M", time.localtime(now))
    date_tag = time.strftime("%Y-%m-%d", time.localtime(now))
    tick_num = max(1, state.tick_count)
    base_cmd = mon.prompt.strip() or f"/{mon.name}"
    repo_cfg = config.repo_config(mon.repo)
    base_ref = repo_cfg.base_ref
    if mon.action == "alert":
        prompt = ""
    elif mon.action == "spawn":
        notify_msg = shlex.quote(f"Scheduled {mon.name} report ready — pick proposals to implement")
        prompt = (
            f"{base_cmd}\n\n"
            f"Scheduled periodic run ({ts_str}, tick #{tick_num}):\n"
            f"- Read `{mem_path}` first for prior runs' baselines, KPIs, and "
            "previously proposed/shipped items.\n"
            f"- Run `{base_cmd}` against the latest `{base_ref}` codebase.\n"
            "- Append a concise summary of key metrics and proposals from this "
            f"run to `{mem_path}`.\n"
            "- Present the report and prioritized proposals, then call "
            f"`orchard notify needs_input {notify_msg}`.\n"
            "- Do NOT edit code, open PRs, or mutate external/production data "
            "without explicit human approval."
        )
    else:
        prompt = (
            f"{base_cmd}\n\n"
            f"Scheduled periodic run ({ts_str}, tick #{tick_num}):\n"
            f"- Read `{mem_path}` first for prior runs' baselines and "
            "previously proposed/shipped items.\n"
            "- Append a concise summary of key metrics and proposals from this "
            f"run to `{mem_path}`.\n"
            "- Do not edit files directly in this persistent monitor session; "
            f'spawn a classic agent via `orchard spawn <slug> "..." --repo '
            f"{repo_cfg.name}` only after human approval."
        )
    return CheckResult(
        status="trigger",
        summary=f"Scheduled {mon.name} run ({mon.schedule})",
        dedup_key=f"{mon.name}:scheduled",
        slug_hint=f"{mon.name}-{date_tag}",
        prompt=prompt,
        cursor=str(int(now)),
    )


def _parse_iso_timestamp(raw: Any) -> float | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _has_pending_ci_checks(pr: dict[str, Any]) -> bool:
    rollup = pr.get("statusCheckRollup")
    if not isinstance(rollup, list):
        return False
    for check in rollup:
        if not isinstance(check, dict):
            continue
        status = str(check.get("status") or "").strip().upper()
        if status in _PENDING_CHECK_STATUSES:
            return True
        state = str(check.get("state") or "").strip().upper()
        if state in _PENDING_CONTEXT_STATES:
            return True
    return False


def _check_dependabot_prs(
    config: OrchardConfig,
    mon: MonitorConfig,
    state: MonitorState,
    *,
    now: float,
) -> CheckResult:
    del config
    proc = _run_gh(
        [
            "pr",
            "list",
            "--repo",
            mon.gh_repo,
            "--author",
            "app/dependabot",
            "--state",
            "open",
            "--limit",
            str(MAX_SEEN_IDS),
            "--json",
            "number,title,headRefOid,createdAt,statusCheckRollup",
        ]
    )
    if proc.returncode != 0:
        return CheckResult(
            status="error",
            summary=f"gh pr list failed: {proc.stderr.strip() or proc.stdout.strip()}",
        )
    try:
        prs = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError as exc:
        return CheckResult(status="error", summary=f"Invalid JSON from gh pr list: {exc}")
    if not isinstance(prs, list):
        return CheckResult(status="error", summary="Unexpected non-list JSON from gh pr list")

    valid_prs = [pr for pr in prs if isinstance(pr, dict) and pr.get("number") is not None]
    if not valid_prs:
        return CheckResult(
            status="ok",
            summary="0 open Dependabot PRs",
            reset_cooldown=True,
        )

    seen = set(state.seen_ids)
    new_prs = [pr for pr in valid_prs if str(pr["number"]) not in seen]
    if not new_prs:
        return CheckResult(
            status="ok",
            summary=f"{len(valid_prs)} open Dependabot PR(s), all already seen",
        )

    # Batch/settle guard: wait if any unseen PR is <20m old and still has pending/running CI.
    settling_nums: list[str] = []
    for pr in new_prs:
        created_ts = _parse_iso_timestamp(pr.get("createdAt"))
        if created_ts is None:
            continue
        if (now - created_ts) < DEPENDABOT_SETTLE_SECONDS and _has_pending_ci_checks(pr):
            settling_nums.append(str(pr["number"]))
    if settling_nums:
        settling_arg = ", ".join(f"#{n}" for n in settling_nums)
        return CheckResult(
            status="ok",
            summary=(
                f"Waiting for Dependabot batch/CI to settle before spawning "
                f"({settling_arg} <20m old with CI still running)"
            ),
        )

    new_nums = [str(pr["number"]) for pr in new_prs]
    all_nums = [str(pr["number"]) for pr in valid_prs]
    new_nums_arg = " ".join(f"#{n}" for n in new_nums)
    all_nums_arg = " ".join(f"#{n}" for n in all_nums)
    date_tag = time.strftime("%Y-%m-%d", time.localtime(now))
    base_cmd = mon.prompt.strip() or "/dependabot"

    pr_lines = "\n".join(
        f"- #{pr['number']}: {str(pr.get('title') or '').strip() or '(no title)'}"
        for pr in valid_prs
    )
    prompt = (
        f"{base_cmd}\n\n"
        f"Repository: `{mon.gh_repo}`\n"
        f"New Dependabot PRs: {new_nums_arg}\n"
        f"All open Dependabot PRs ({len(all_nums)}): {all_nums_arg}\n"
        f"{pr_lines}\n\n"
        "Instructions:\n"
        "1. Assess the safety of each open Dependabot PR (release notes/breaking changes, "
        "lockfile/build/test impact, and CI status).\n"
        "2. Bundle all safe Dependabot updates into a single normal-branch PR (`gh pr create`) "
        "so all required CI checks run on the combined changes.\n"
        "3. Monitor CI checks and mergeability until all checks are green and conflict-free.\n"
        "4. Once the bundled PR is green, close the superseded Dependabot PRs referencing the "
        "bundled PR, and report any unsafe/held PRs with your rationale.\n"
        "5. Do NOT auto-merge the bundled PR — call `orchard notify ready_for_review` when it is "
        "green and mergeable (or `orchard notify done` if all PRs are unsafe/held and no PR is "
        "warranted)."
    )

    return CheckResult(
        status="trigger",
        summary=(
            f"{len(new_nums)} new Dependabot PR(s): {new_nums_arg} ({len(all_nums)} total open)"
        ),
        dedup_key=f"{mon.name}:{','.join(sorted(new_nums))}",
        slug_hint=f"{mon.name}-{date_tag}",
        prompt=prompt,
        new_seen_ids=new_nums,
        cursor=new_nums[0],
    )


BUILTIN_CHECKS = {
    "github_workflow": _check_github_workflow,
    "github_issues": _check_github_issues,
    "dependabot_prs": _check_dependabot_prs,
    "triage": _check_triage,
    "scheduled_skill": _check_scheduled_skill,
}


def _run_script_check(
    config: OrchardConfig,
    mon: MonitorConfig,
    state: MonitorState,
    *,
    now: float,
) -> CheckResult:
    del state, now
    if not mon.command.strip():
        return CheckResult(status="error", summary=f"Monitor {mon.name!r} has empty command")
    store = MonitorStore(config)
    env = os.environ.copy()
    env["ORCHARD_MONITOR"] = mon.name
    env["ORCHARD_MONITOR_STATE"] = str(store._path(mon.name))
    env["ORCHARD_MONITOR_MEMORY"] = str(store.memory_path(mon.name))
    env["ORCHARD_CONFIG"] = str(config.config_path)
    env["ORCHARD_CONTEXT"] = config.context
    repo_cwd = config.repo_config(mon.repo).path
    proc = subprocess.run(
        ["bash", "-lc", mon.command],
        cwd=repo_cwd if repo_cwd.exists() else None,
        env=env,
        text=True,
        capture_output=True,
        timeout=120.0,
    )
    stdout = proc.stdout.strip()
    stderr = proc.stderr.strip()
    if stdout:
        try:
            payload = json.loads(stdout)
            if isinstance(payload, dict) and "status" in payload:
                return CheckResult(
                    status=str(payload["status"]),
                    summary=str(payload.get("summary", "")) or f"status={payload['status']}",
                    dedup_key=str(payload.get("dedup_key", "")),
                    slug_hint=str(payload.get("slug_hint", "")),
                    prompt=str(payload.get("prompt", "")),
                    new_seen_ids=[str(x) for x in payload.get("new_seen_ids", [])],
                    cursor=str(payload.get("cursor", "")),
                    reset_cooldown=bool(payload.get("reset_cooldown", False)),
                )
        except json.JSONDecodeError:
            pass
    if proc.returncode == 0:
        return CheckResult(
            status="ok",
            summary=(stdout.splitlines()[-1] if stdout else "ok"),
            reset_cooldown=True,
        )
    detail = (stderr or stdout or f"exit code {proc.returncode}").splitlines()[-1]
    return CheckResult(status="alert", summary=detail)


def _execute_check(
    config: OrchardConfig,
    mon: MonitorConfig,
    state: MonitorState,
    *,
    now: float,
) -> CheckResult:
    if mon.kind == "builtin":
        fn = BUILTIN_CHECKS.get(mon.builtin)
        if fn is None:
            return CheckResult(
                status="error",
                summary=f"Unknown builtin check {mon.builtin!r}",
            )
        return fn(config, mon, state, now=now)
    return _run_script_check(config, mon, state, now=now)


def _active_monitor_tasks(store: TaskStore, monitor_name: str) -> list[TaskRecord]:
    source_tag = f"monitor:{monitor_name}"
    return [
        t
        for t in store.list_all()
        if t.source == source_tag and t.status not in (STATUS_DONE, STATUS_STOPPED)
    ]


def _unique_slug(store: TaskStore, raw_hint: str, now: float) -> str:
    base = sanitize_slug(raw_hint)
    if store.get(base) is None and store.get_archived(base) is None:
        return base
    suffix = time.strftime("%m%d-%H%M", time.localtime(now))
    candidate = sanitize_slug(f"{base[:50]}-{suffix}")
    if store.get(candidate) is None and store.get_archived(candidate) is None:
        return candidate
    return sanitize_slug(f"{base[:45]}-{int(now) % 100000}")


def _spawn_classic_agent(
    config: OrchardConfig,
    mon: MonitorConfig,
    result: CheckResult,
    *,
    now: float,
) -> TaskRecord:
    store = TaskStore(config)
    repo_name = config.repo_config(mon.repo).name
    slug = _unique_slug(store, result.slug_hint or f"{mon.name}-{int(now)}", now)
    wt_path, branch = create_ephemeral_worktree(
        config,
        slug,
        repo=repo_name,
        fetch=True,
    )
    from orchard.transfer import lookup_prior_conversation_id

    prior_cid = lookup_prior_conversation_id(mon.agent, wt_path)
    session = spawn_agent_tmux(
        config,
        slug=slug,
        agent=mon.agent,
        branch=branch,
        worktree=wt_path,
        repo=repo_name,
        prompt=result.prompt,
    )
    task = TaskRecord(
        slug=slug,
        agent=mon.agent,
        branch=branch,
        worktree=str(wt_path),
        tmux_session=session,
        prompt=result.prompt,
        repo=repo_name,
        status=STATUS_RUNNING,
        message=f"Auto-spawned by monitor {mon.name}",
        prior_conversation_id=prior_cid,
        source=f"monitor:{mon.name}",
        dedup_key=result.dedup_key,
        auto_cleanup_on_done=mon.auto_cleanup_on_done,
    )
    store.save(task)
    return task


def _pane_current_command(session: str) -> str:
    proc = subprocess.run(
        ["tmux", "display-message", "-p", "-t", session, "#{pane_current_command}"],
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip().lower()


def _is_pane_at_shell(session: str, pane_text: str) -> bool:
    """Return True if the persistent agent exited and the tmux pane dropped to a shell."""
    if "[orchard] agent exited" in pane_text.lower():
        return True
    if classify_pane(pane_text) != "unknown":
        return False
    return _pane_current_command(session) in _SHELL_COMMANDS


def _send_tmux_prompt(config: OrchardConfig, session: str, prompt: str) -> None:
    """Deliver a (possibly multi-line) prompt to an idle tmux session via bracketed paste."""
    buf_name = f"orchard-{config.context}-wake-{os.getpid()}"
    payload = prompt.rstrip("\r\n")
    load = subprocess.run(
        ["tmux", "load-buffer", "-b", buf_name, "-"],
        input=payload,
        text=True,
        capture_output=True,
    )
    if load.returncode != 0:
        raise AgentError(f"tmux load-buffer failed: {load.stderr.strip()}")
    paste = subprocess.run(
        ["tmux", "paste-buffer", "-p", "-d", "-b", buf_name, "-t", session],
        text=True,
        capture_output=True,
    )
    if paste.returncode != 0:
        raise AgentError(f"tmux paste-buffer failed: {paste.stderr.strip()}")
    if PASTE_ENTER_DELAY_SECONDS > 0:
        time.sleep(PASTE_ENTER_DELAY_SECONDS)
    enter = subprocess.run(
        ["tmux", "send-keys", "-t", session, "Enter"],
        text=True,
        capture_output=True,
    )
    if enter.returncode != 0:
        raise AgentError(f"tmux send-keys failed: {enter.stderr.strip()}")


def _wake_persistent_agent(
    config: OrchardConfig,
    mon: MonitorConfig,
    state: MonitorState,
    result: CheckResult,
) -> tuple[str, str]:
    """Start, restart, or wake a persistent monitor tmux session. Returns (status, note)."""
    session = state.persistent_session or monitor_tmux_session_name(config, mon.name)
    repo_cfg = config.repo_config(mon.repo)
    work_dir = repo_cfg.path
    restarted = False

    if tmux_session_exists(session):
        pane = _capture_pane_text(session) or ""
        if _is_pane_at_shell(session, pane):
            kill_tmux_session(session)
            restarted = True
        else:
            pane_state = classify_pane(pane)
            if pane_state in ("active", "bg_active"):
                return MON_STATUS_OK, f"Persistent session {session} is still busy; skipped wake"
            if pane_state in ("question_prompt", "trust_prompt"):
                label = pane_state.replace("_", " ")
                return (
                    MON_STATUS_ALERT,
                    f"Persistent session {session} is waiting for input ({label}); skipped wake",
                )
            _send_tmux_prompt(config, session, result.prompt)
            return MON_STATUS_WOKEN, f"Woke persistent session {session}"

    # Start or restart the persistent session (runs in repo root; never edits directly).
    slug = f"mon-{mon.name}"
    conv_id = state.persistent_conversation_id
    if mon.agent == "agy" and not conv_id:
        conv_id = lookup_agy_conversation_id(work_dir)
    launched_session = spawn_agent_tmux(
        config,
        slug=slug,
        agent=mon.agent,
        branch=mon.branch,
        worktree=work_dir,
        repo=repo_cfg.name,
        prompt=result.prompt,
        resume=False,
        conversation_id=conv_id,
    )
    state.persistent_session = launched_session
    if mon.agent == "agy":
        state.persistent_conversation_id = lookup_agy_conversation_id(work_dir) or conv_id
    verb = "Restarted" if restarted else "Started"
    return MON_STATUS_WOKEN, f"{verb} persistent session {launched_session}"


def sync_persistent_monitors(config: OrchardConfig, *, now: float | None = None) -> list[str]:
    """Transition idle persistent `wake` monitors from `woken` (or modal `alert`) back to `ok`."""
    t = time.time() if now is None else now
    mon_store = MonitorStore(config)
    updated: list[str] = []

    for name, mon in config.monitors.items():
        if mon.action != "wake":
            continue

        lock_file = open(mon_store.lock_path(name), "a+", encoding="utf-8")
        try:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue

            state = mon_store.get(name)
            if state.paused or state.effective_mode(mon) != "active":
                continue

            is_modal_alert = (
                state.status == MON_STATUS_ALERT
                and "waiting for input" in state.last_summary.lower()
            )
            if state.status != MON_STATUS_WOKEN and not is_modal_alert:
                continue
            wake_ts = state.last_woken_at or state.last_run_at
            if state.status == MON_STATUS_WOKEN and (t - wake_ts) < PERSISTENT_WAKE_SETTLE_SECONDS:
                continue

            session = state.persistent_session or monitor_tmux_session_name(config, mon.name)
            new_status = state.status
            new_summary = state.last_summary

            if not tmux_session_exists(session):
                new_status = MON_STATUS_OK
                new_summary = f"Sweep complete ({session} exited); waiting for next tick"
            else:
                pane = _capture_pane_text(session) or ""
                if _is_pane_at_shell(session, pane):
                    new_status = MON_STATUS_OK
                    new_summary = f"Sweep complete ({session} idle); waiting for next tick"
                else:
                    pane_state = classify_pane(pane)
                    if pane_state == "idle_prompt":
                        new_status = MON_STATUS_OK
                        new_summary = f"Sweep complete ({session} idle); waiting for next tick"
                    elif pane_state in ("question_prompt", "trust_prompt"):
                        label = pane_state.replace("_", " ")
                        new_status = MON_STATUS_ALERT
                        new_summary = f"Persistent session {session} is waiting for input ({label})"
                    elif is_modal_alert and pane_state in ("active", "bg_active"):
                        new_status = MON_STATUS_WOKEN
                        new_summary = f"Persistent session {session} resumed"

            if new_status != state.status or new_summary != state.last_summary:
                state.status = new_status
                state.last_summary = new_summary
                if new_status == MON_STATUS_OK:
                    state.last_ok_at = t
                mon_store.save(state)
                mon_store.append_log(mon.name, f"[{state.status}] {state.last_summary}", now=t)
                updated.append(name)
        finally:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            lock_file.close()

    return updated


def set_monitor_mode(mon_store: MonitorStore, name: str, mode: str) -> MonitorState:
    """Switch a monitor's mode override; make alert-state monitors due immediately on active."""
    st = mon_store.get(name)
    st.mode_override = mode
    if mode == "active" and st.status == MON_STATUS_ALERT:
        st.next_run_at = 0.0
    mon_store.save(st)
    return st


def cleanup_done_monitor_tasks(config: OrchardConfig) -> list[str]:
    """Archive or purge monitor-spawned tasks marked `done` with auto_cleanup_on_done set."""
    store = TaskStore(config)
    mon_store = MonitorStore(config)
    broker = PoolBroker(config)
    cleaned: list[str] = []

    for task in store.list_all():
        if task.status != STATUS_DONE:
            continue
        if task.auto_cleanup_on_done not in ("archive", "purge"):
            continue
        if task.source.startswith("monitor:"):
            mon_name = task.source.removeprefix("monitor:")
            mstate = mon_store.get(mon_name)
            mstate.last_outcome = task.message or "Completed (auto-cleaned)"
            if mstate.active_task_slug == task.slug:
                mstate.active_task_slug = ""
            mon_store.save(mstate)
            mon_store.append_log(
                mon_name,
                f"Auto-{task.auto_cleanup_on_done}d done task {task.slug}: {mstate.last_outcome}",
            )
        try:
            if task.auto_cleanup_on_done == "purge":
                purge_active_task(config, store, broker, task, force=True)
            else:
                archive_task(config, store, broker, task, force=True)
            cleaned.append(task.slug)
        except Exception:
            continue
    return cleaned


def run_monitor_once(
    config: OrchardConfig,
    mon: MonitorConfig,
    *,
    now: float | None = None,
    dry_run: bool = False,
) -> MonitorState:
    """Execute one check + dedup + escalation cycle for a single monitor."""
    t = time.time() if now is None else now
    mon_store = MonitorStore(config)
    task_store = TaskStore(config)
    state = mon_store.get(mon.name)

    lock_file = open(mon_store.lock_path(mon.name), "a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            mon_store.append_log(mon.name, "Skipped: previous tick still running", now=t)
            return state

        state.status = MON_STATUS_RUNNING
        state.last_run_at = t
        state.next_run_at = t + mon.interval_seconds
        state.tick_count += 1
        mon_store.save(state)

        try:
            result = _execute_check(config, mon, state, now=t)
        except Exception as exc:
            state.status = MON_STATUS_ERROR
            state.last_error = str(exc)
            state.last_summary = f"Check error: {exc}"
            mon_store.save(state)
            mon_store.append_log(mon.name, state.last_summary, now=t)
            return state

        state.last_error = ""
        if result.cursor:
            state.cursor = result.cursor

        # Refresh active_task_slug against live TaskStore.
        active_tasks = _active_monitor_tasks(task_store, mon.name)
        state.active_task_slug = active_tasks[0].slug if active_tasks else ""

        if result.reset_cooldown:
            state.cooldown_until = 0.0
            state.last_dedup_key = ""

        if result.status == "ok":
            state.status = MON_STATUS_OK
            state.last_ok_at = t
            state.last_summary = result.summary
            state.add_seen_ids(result.new_seen_ids)
        elif result.status == "error":
            state.status = MON_STATUS_ERROR
            state.last_error = result.summary
            state.last_summary = result.summary
        elif result.status == "alert" or mon.action == "alert":
            state.status = MON_STATUS_ALERT
            state.last_summary = result.summary
            state.add_seen_ids(result.new_seen_ids)
        elif result.status == "trigger":
            eff_mode = "observe" if dry_run else state.effective_mode(mon)
            if eff_mode == "observe":
                state.status = MON_STATUS_ALERT
                state.last_summary = f"[observe] would {mon.action}: {result.summary}"
            else:
                state.prune_spawn_timestamps(t)
                # Gate 1: active task singleton (for spawn monitors).
                if (
                    mon.action == "spawn"
                    and mon.max_active_tasks > 0
                    and len(active_tasks) >= mon.max_active_tasks
                ):
                    state.status = MON_STATUS_ALERT
                    state.last_summary = (
                        f"Suppressed (active task {active_tasks[0].slug}): {result.summary}"
                    )
                # Gate 2: failure-signature cooldown.
                elif (
                    mon.cooldown_hours > 0
                    and result.dedup_key
                    and result.dedup_key == state.last_dedup_key
                    and t < state.cooldown_until
                ):
                    rem_min = max(1, int((state.cooldown_until - t) / 60))
                    state.status = MON_STATUS_ALERT
                    state.last_summary = (
                        f"Suppressed (cooldown {rem_min}m for {result.dedup_key}): {result.summary}"
                    )
                    state.add_seen_ids(result.new_seen_ids)
                # Gate 3: daily spawn budget.
                elif (
                    mon.max_spawns_per_day > 0
                    and len(state.spawn_timestamps) >= mon.max_spawns_per_day
                ):
                    state.status = MON_STATUS_ALERT
                    state.last_summary = (
                        f"Suppressed (daily limit {mon.max_spawns_per_day}/24h): {result.summary}"
                    )
                else:
                    # Escalate!
                    if mon.action == "spawn":
                        try:
                            if mon.builtin == "scheduled_skill":
                                mon_store.memory_path(mon.name, create=True)
                            task = _spawn_classic_agent(config, mon, result, now=t)
                            state.status = MON_STATUS_SPAWNED
                            state.active_task_slug = task.slug
                            state.last_spawned_slug = task.slug
                            state.last_summary = f"Spawned {task.slug}: {result.summary}"
                            state.spawn_timestamps.append(t)
                            state.add_seen_ids(result.new_seen_ids)
                            if result.dedup_key:
                                state.last_dedup_key = result.dedup_key
                                if mon.cooldown_hours > 0:
                                    state.cooldown_until = t + mon.cooldown_hours * 3600.0
                        except (WorktreeError, AgentError, ValueError, KeyError, OSError) as exc:
                            state.status = MON_STATUS_ERROR
                            state.last_error = str(exc)
                            state.last_summary = f"Spawn failed: {exc}"
                    elif mon.action == "wake":
                        try:
                            if mon.builtin == "scheduled_skill":
                                mon_store.memory_path(mon.name, create=True)
                            wake_status, note = _wake_persistent_agent(config, mon, state, result)
                            state.status = wake_status
                            state.last_summary = f"{note}: {result.summary}"
                            if wake_status == MON_STATUS_WOKEN:
                                state.last_woken_at = time.time() if now is None else now
                                state.spawn_timestamps.append(t)
                                state.add_seen_ids(result.new_seen_ids)
                                if result.dedup_key:
                                    state.last_dedup_key = result.dedup_key
                                    if mon.cooldown_hours > 0:
                                        state.cooldown_until = t + mon.cooldown_hours * 3600.0
                        except (AgentError, ValueError, KeyError, OSError) as exc:
                            state.status = MON_STATUS_ERROR
                            state.last_error = str(exc)
                            state.last_summary = f"Wake failed: {exc}"

        mon_store.save(state)
        mon_store.append_log(mon.name, f"[{state.status}] {state.last_summary}", now=t)
        return state
    finally:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock_file.close()


def tick_all_monitors(
    config: OrchardConfig,
    *,
    only: str | None = None,
    force: bool = False,
    dry_run: bool = False,
    now: float | None = None,
) -> tuple[list[MonitorState], list[str]]:
    """Clean up done tasks, sync persistent monitors, then run due (or forced) monitors."""
    t = time.time() if now is None else now
    cleaned = cleanup_done_monitor_tasks(config)
    sync_persistent_monitors(config, now=t)
    mon_store = MonitorStore(config)
    results: list[MonitorState] = []

    targets = {only: config.monitors[only]} if only is not None else dict(config.monitors)
    for name, mon in targets.items():
        if not mon.enabled and not force:
            continue
        state = mon_store.get(name)
        if state.paused and not force:
            if state.status != MON_STATUS_PAUSED:
                state.status = MON_STATUS_PAUSED
                mon_store.save(state)
            continue
        if not force and state.next_run_at > t:
            continue
        results.append(run_monitor_once(config, mon, now=t, dry_run=dry_run))
    return results, cleaned


def install_systemd_timer(config: OrchardConfig, *, enable: bool = True) -> tuple[Path, Path, str]:
    """Write ~/.config/systemd/user/<prefix>-tick.{service,timer} and optionally enable it."""
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    cli_cmd = orchard_cli_command(config)
    service_name = f"{config.systemd_unit_prefix}-tick.service"
    timer_name = f"{config.systemd_unit_prefix}-tick.timer"
    service_path = unit_dir / service_name
    timer_path = unit_dir / timer_name

    service_body = (
        "[Unit]\n"
        f"Description=Orchard ({config.context}) periodic monitor tick\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"Environment=ORCHARD_CONFIG={config.config_path}\n"
        f"Environment=ORCHARD_CONTEXT={config.context}\n"
        f"ExecStart=/usr/bin/env bash -lc {shlex.quote(f'{cli_cmd} tick')}\n"
    )
    timer_body = (
        "[Unit]\n"
        f"Description=Orchard ({config.context}) periodic monitor tick\n\n"
        "[Timer]\n"
        "OnBootSec=30s\n"
        "OnUnitActiveSec=60s\n"
        "AccuracySec=5s\n"
        f"Unit={service_name}\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    service_path.write_text(service_body, encoding="utf-8")
    timer_path.write_text(timer_body, encoding="utf-8")

    note = f"Wrote {service_path} and {timer_path}."
    if enable and shutil.which("systemctl"):
        reload_p = subprocess.run(
            ["systemctl", "--user", "daemon-reload"], text=True, capture_output=True
        )
        en_p = subprocess.run(
            ["systemctl", "--user", "enable", "--now", timer_name],
            text=True,
            capture_output=True,
        )
        if reload_p.returncode == 0 and en_p.returncode == 0:
            note += f" Enabled and started {timer_name}."
        else:
            err = (en_p.stderr or reload_p.stderr).strip()
            note += f" (systemctl enable failed: {err})"
    return service_path, timer_path, note


def _is_launchd_gui_domain_unavailable(proc: subprocess.CompletedProcess[str]) -> bool:
    """Return True when `launchctl bootstrap gui/<uid>` fails because no GUI session exists."""
    if proc.returncode in (113, 125):
        return True
    output = f"{proc.stderr or ''}\n{proc.stdout or ''}".lower()
    return any(
        needle in output
        for needle in (
            "domain does not support specified action",
            "could not find domain",
            "domain does not exist",
        )
    )


def _format_launchctl_error(proc: subprocess.CompletedProcess[str]) -> str:
    return (proc.stderr or proc.stdout or "").strip() or f"exit {proc.returncode}"


def _bootout_launchd_domain(domain: str, label: str) -> None:
    """Unload any prior instance of `label` from `domain`, ignoring unloaded errors."""
    subprocess.run(
        ["launchctl", "bootout", f"{domain}/{label}"],
        text=True,
        capture_output=True,
    )


def _bootstrap_launchd_domain(
    domain: str, label: str, plist_path: Path
) -> subprocess.CompletedProcess[str]:
    """Bootout any prior instance and bootstrap `plist_path` into the given launchd domain."""
    _bootout_launchd_domain(domain, label)
    return subprocess.run(
        ["launchctl", "bootstrap", domain, str(plist_path)],
        text=True,
        capture_output=True,
    )


def install_launchd_timer(config: OrchardConfig, *, enable: bool = True) -> tuple[Path, str]:
    """Write ~/Library/LaunchAgents/<label>.plist and optionally bootstrap it."""
    home = Path.home()
    agents_dir = home / "Library" / "LaunchAgents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    label = f"{config.launchd_label_prefix}.tick"
    plist_path = agents_dir / f"{label}.plist"

    logs_dir = MonitorStore(config).logs_dir
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = logs_dir / f"{config.systemd_unit_prefix}-tick.launchd.log"

    orchard_bin = shutil.which("orchard")
    if orchard_bin:
        program_args = [orchard_bin, "tick"]
    else:
        program_args = [sys.executable, "-m", "orchard.cli", "tick"]

    default_path_entries = [
        str(home / ".local" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]
    current_path_entries = [
        entry
        for entry in os.environ.get("PATH", "").split(os.pathsep)
        if entry and os.path.isabs(entry)
    ]
    path_entries = list(dict.fromkeys([*current_path_entries, *default_path_entries]))
    plist_payload: dict[str, Any] = {
        "Label": label,
        "LimitLoadToSessionType": ["Aqua", "Background"],
        "ProgramArguments": program_args,
        "StartInterval": 60,
        "RunAtLoad": True,
        "EnvironmentVariables": {
            "ORCHARD_CONFIG": str(config.config_path),
            "ORCHARD_CONTEXT": config.context,
            "PATH": ":".join(path_entries),
        },
        "StandardOutPath": str(log_path),
        "StandardErrorPath": str(log_path),
    }
    plist_path.write_bytes(plistlib.dumps(plist_payload, fmt=plistlib.FMT_XML, sort_keys=True))

    note = f"Wrote {plist_path}."
    if enable and shutil.which("launchctl"):
        uid = os.getuid()
        gui_domain = f"gui/{uid}"
        user_domain = f"user/{uid}"
        gui_boot_p = _bootstrap_launchd_domain(gui_domain, label, plist_path)
        if gui_boot_p.returncode == 0:
            # Clear any stale headless instance left in user/<uid> from an earlier SSH-only run.
            _bootout_launchd_domain(user_domain, label)
            note += f" Bootstrapped {label} in {gui_domain}."
        elif _is_launchd_gui_domain_unavailable(gui_boot_p):
            user_boot_p = _bootstrap_launchd_domain(user_domain, label, plist_path)
            if user_boot_p.returncode == 0:
                note += f" Bootstrapped {label} in {user_domain}."
            else:
                gui_err = _format_launchctl_error(gui_boot_p)
                user_err = _format_launchctl_error(user_boot_p)
                note += (
                    f" (launchctl bootstrap failed: "
                    f"{gui_domain}: {gui_err}; {user_domain}: {user_err})"
                )
        else:
            err = _format_launchctl_error(gui_boot_p)
            note += f" (launchctl bootstrap failed in {gui_domain}: {err})"
    return plist_path, note


def install_timer(config: OrchardConfig, *, enable: bool = True) -> tuple[list[Path], str]:
    """Install a 1-minute `orchard tick` timer (launchd on macOS, systemd --user on Linux)."""
    if sys.platform == "darwin":
        plist_path, note = install_launchd_timer(config, enable=enable)
        return [plist_path], note
    service_path, timer_path, note = install_systemd_timer(config, enable=enable)
    return [service_path, timer_path], note
