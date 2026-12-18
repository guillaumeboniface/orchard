"""Reaper for expired leases, dead agent sessions, and live tmux state sync."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from orchard.agents import lookup_agy_conversation_id, tmux_session_exists
from orchard.broker import PoolBroker
from orchard.config import OrchardConfig
from orchard.tasks import (
    STATUS_BLOCKED,
    STATUS_NEEDS_INPUT,
    STATUS_READY_FOR_REVIEW,
    STATUS_READY_FOR_VISUAL,
    STATUS_RUNNING,
    STATUS_STOPPED,
    TaskRecord,
    TaskStore,
)

AUTO_IDLE_MESSAGE = "Waiting for your reply"
TRUST_PROMPT_MESSAGE = "Waiting for workspace trust confirmation"
QUESTION_PROMPT_MESSAGE = "Waiting for your answer / confirmation"

NOTIFY_SETTLE_SECONDS = 10.0
PROMPT_IDLE_SETTLE_SECONDS = 4.0

RESUMABLE_STATUSES = (
    STATUS_NEEDS_INPUT,
    STATUS_READY_FOR_REVIEW,
    STATUS_READY_FOR_VISUAL,
    STATUS_BLOCKED,
)

AUTO_MESSAGES = (
    AUTO_IDLE_MESSAGE,
    TRUST_PROMPT_MESSAGE,
    QUESTION_PROMPT_MESSAGE,
    "Idle / waiting for input (auto-detected)",
)

ACTIVE_WORK_MARKERS = (
    "esc to cancel",
    "esc to interrupt",
)

TRUST_PROMPT_MARKERS = (
    "do you trust the contents of this project?",
    "yes, i trust this folder",
)

MODAL_PROMPT_MARKERS = (
    "↑/↓ navigate",
    "enter confirm",
    "enter submit",
    "enter select",
    "space toggle",
    "space to toggle",
    "tab next",
    "select an option",
    "type your answer",
    "allow once",
    "allow always",
    "yes, allow",
)

BG_WORK_RE = re.compile(r"\b\d+\s+(?:subagent|task)\(s\)", re.IGNORECASE)


@dataclass
class ReapReport:
    reaped_leases: list[str] = field(default_factory=list)
    reaped_waiters: list[str] = field(default_factory=list)
    stopped_tasks: list[str] = field(default_factory=list)
    cleaned_monitor_tasks: list[str] = field(default_factory=list)


def _capture_pane_text(session: str) -> str | None:
    proc = subprocess.run(
        ["tmux", "capture-pane", "-t", session, "-p", "-S", "-25"],
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout


def classify_pane(pane_text: str) -> str:
    """Classify a live agent tmux pane into:
    'trust_prompt', 'question_prompt', 'active', 'bg_active', 'idle_prompt', 'unknown'.
    """
    non_empty = [line for line in pane_text.splitlines() if line.strip()]
    tail_lines = non_empty[-10:]
    tail = "\n".join(tail_lines).lower()
    full_lower = pane_text.lower()

    if any(marker in full_lower for marker in TRUST_PROMPT_MARKERS):
        return "trust_prompt"
    if any(marker in tail for marker in MODAL_PROMPT_MARKERS):
        return "question_prompt"
    if any(marker in tail for marker in ACTIVE_WORK_MARKERS):
        return "active"
    if BG_WORK_RE.search(tail):
        return "bg_active"
    if "? for shortcuts" in tail:
        return "idle_prompt"
    return "unknown"


def poll_agent_activity(config: OrchardConfig, *, now: float | None = None) -> list[TaskRecord]:
    """Sync task statuses with live tmux pane state."""
    t = time.time() if now is None else now
    threshold = config.defaults.idle_attention_seconds

    store = TaskStore(config)
    broker = PoolBroker(config)
    pool_status = broker.status()
    active_lease_holders = {
        lease.holder for lease in pool_status["slots"].values() if lease is not None
    }

    act_dir = config.paths.state_dir / "activity"
    act_dir.mkdir(parents=True, exist_ok=True)
    newly_needing_attention: list[TaskRecord] = []

    watched = (STATUS_RUNNING, *RESUMABLE_STATUSES)
    for task in store.list_all():
        needs_cid = (
            task.agent == "agy" and not task.conversation_id and task.status != STATUS_STOPPED
        )
        is_watched = task.status in watched
        if not is_watched and not needs_cid:
            continue
        if not tmux_session_exists(task.tmux_session):
            continue
        if needs_cid:
            cid = lookup_agy_conversation_id(Path(task.worktree))
            if cid and cid != task.prior_conversation_id:

                def _set_cid(rec: TaskRecord, new_cid: str = cid) -> bool:
                    if rec.conversation_id or new_cid == rec.prior_conversation_id:
                        return False
                    rec.conversation_id = new_cid
                    return True

                updated = store.update_if_exists(task.slug, _set_cid, touch=False)
                if updated is None:
                    continue
                task = updated
        if not is_watched:
            continue

        pane_text = _capture_pane_text(task.tmux_session)
        if pane_text is None:
            continue
        pane_hash = hashlib.sha256(pane_text.encode("utf-8", errors="replace")).hexdigest()
        pane_state = classify_pane(pane_text)

        act_path = act_dir / f"{task.slug}.json"
        prev: dict[str, object] = {}
        try:
            prev = json.loads(act_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            pass

        prev_hash = str(prev.get("hash", ""))
        last_change = float(prev.get("last_change", t))
        pane_changed = pane_hash != prev_hash

        if pane_changed:
            last_change = t
            act_path.write_text(
                json.dumps({"hash": pane_hash, "last_change": last_change}),
                encoding="utf-8",
            )

        if pane_state in ("trust_prompt", "question_prompt"):
            msg = TRUST_PROMPT_MESSAGE if pane_state == "trust_prompt" else QUESTION_PROMPT_MESSAGE
            if task.status != STATUS_NEEDS_INPUT or task.message != msg:

                def _set_modal(rec: TaskRecord, new_msg: str = msg) -> bool:
                    if rec.status == STATUS_NEEDS_INPUT and rec.message == new_msg:
                        return False
                    rec.status = STATUS_NEEDS_INPUT
                    rec.message = new_msg
                    return True

                updated = store.update_if_exists(task.slug, _set_modal)
                if updated is not None:
                    newly_needing_attention.append(updated)
            continue

        is_actively_working = pane_state in ("active", "bg_active")
        settled = (t - task.updated_at) >= NOTIFY_SETTLE_SECONDS

        if task.status in RESUMABLE_STATUSES:
            should_resume = (
                (is_actively_working and (settled or task.message in AUTO_MESSAGES))
                or (pane_changed and task.message in AUTO_MESSAGES and pane_state != "idle_prompt")
                or (pane_changed and bool(prev_hash) and settled and pane_state != "idle_prompt")
            )
            if should_resume:

                def _set_running(rec: TaskRecord) -> bool:
                    rec.status = STATUS_RUNNING
                    rec.message = ""
                    return True

                store.update_if_exists(task.slug, _set_running)
            continue

        if is_actively_working or task.slug in active_lease_holders:
            continue

        if pane_state == "idle_prompt" and (t - last_change) >= PROMPT_IDLE_SETTLE_SECONDS:

            def _set_idle(rec: TaskRecord) -> bool:
                rec.status = STATUS_NEEDS_INPUT
                rec.message = AUTO_IDLE_MESSAGE
                return True

            updated = store.update_if_exists(task.slug, _set_idle)
            if updated is not None:
                newly_needing_attention.append(updated)
        elif threshold > 0 and not pane_changed and (t - last_change) >= threshold:

            def _set_stalled(rec: TaskRecord) -> bool:
                rec.status = STATUS_NEEDS_INPUT
                rec.message = AUTO_IDLE_MESSAGE
                return True

            updated = store.update_if_exists(task.slug, _set_stalled)
            if updated is not None:
                newly_needing_attention.append(updated)

    return newly_needing_attention


def reap_all(config: OrchardConfig) -> ReapReport:
    report = ReapReport()
    broker = PoolBroker(config)
    store = TaskStore(config)

    reaped_leases, reaped_waiters = broker.reap()
    report.reaped_leases.extend(reaped_leases)
    report.reaped_waiters.extend(reaped_waiters)

    for task in store.list_all():
        if task.status == STATUS_RUNNING and not tmux_session_exists(task.tmux_session):
            task.status = STATUS_STOPPED
            if not task.message:
                task.message = "tmux session exited"
            store.save(task)
            report.stopped_tasks.append(task.slug)
            broker.release_holder(task.slug)

    from orchard.monitors import cleanup_done_monitor_tasks

    report.cleaned_monitor_tasks.extend(cleanup_done_monitor_tasks(config))
    return report
