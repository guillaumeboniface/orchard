"""Shared task lifecycle helpers: archive, resume, revive, and permanent purge."""

from __future__ import annotations

from pathlib import Path

from orchard.agents import (
    kill_tmux_session,
    lookup_agy_conversation_id,
    spawn_agent_tmux,
    tmux_session_exists,
)
from orchard.broker import PoolBroker
from orchard.config import OrchardConfig
from orchard.hooks import run_hook
from orchard.previews import PreviewStore
from orchard.reaper import AUTO_MESSAGES
from orchard.tasks import STATUS_RUNNING, TaskRecord, TaskStore
from orchard.worktree import (
    create_ephemeral_worktree,
    delete_archive_wip_ref,
    delete_branch,
    remove_ephemeral_worktree,
    restore_archive_wip_ref,
    save_archive_wip_ref,
)


def archive_task(
    config: OrchardConfig,
    store: TaskStore,
    broker: PoolBroker,
    task: TaskRecord,
    *,
    force: bool = False,
) -> tuple[TaskRecord, bool]:
    """Stop agent, remove worktree, preserve git branch + WIP ref + conversation ID in archive."""
    wt = Path(task.worktree)
    if task.agent == "agy" and not task.conversation_id:
        cid = lookup_agy_conversation_id(wt)
        if cid and cid != task.prior_conversation_id:
            task.conversation_id = cid
    elif task.agent in ("claude", "codex") and not task.conversation_id and wt.exists():
        from orchard.transfer import lookup_agent_session_id

        cid = lookup_agent_session_id(
            task.agent,
            wt,
            exclude_id=task.prior_conversation_id,
            min_mtime=max(0.0, task.created_at - 5.0) if task.created_at > 0.0 else 0.0,
        )
        if cid and cid != task.prior_conversation_id:
            task.conversation_id = cid

    saved_wip = save_archive_wip_ref(config, task.slug, wt, repo=task.repo)
    kill_tmux_session(task.tmux_session)
    broker.release_holder(task.slug)
    remove_ephemeral_worktree(
        config, wt, repo=task.repo, branch=None, slug=task.slug, force=force or saved_wip
    )
    PreviewStore(config).remove_for_task(task.slug, include_copied=False)
    archived = store.archive(task)
    run_hook(
        config,
        "on_archive",
        slug=archived.slug,
        repo=archived.repo,
        branch=archived.branch,
        worktree=wt,
        status=archived.status,
    )
    return archived, saved_wip


def purge_active_task(
    config: OrchardConfig,
    store: TaskStore,
    broker: PoolBroker,
    task: TaskRecord,
    *,
    force: bool = False,
    keep_branch: bool = False,
) -> None:
    """Permanently stop and delete an active task without archiving it."""
    kill_tmux_session(task.tmux_session)
    broker.release_holder(task.slug)
    remove_ephemeral_worktree(
        config,
        Path(task.worktree),
        repo=task.repo,
        branch=None if keep_branch else task.branch,
        slug=task.slug,
        force=force,
    )
    delete_archive_wip_ref(config, task.slug, repo=task.repo)
    PreviewStore(config).remove_for_task(task.slug, include_copied=True)
    store.delete(task.slug)
    run_hook(
        config,
        "on_purge",
        slug=task.slug,
        repo=task.repo,
        branch=task.branch,
        worktree=task.worktree,
    )


def purge_archived_task(config: OrchardConfig, store: TaskStore, task: TaskRecord) -> None:
    """Permanently delete an archived task record, its WIP ref, and its git branch."""
    delete_archive_wip_ref(config, task.slug, repo=task.repo)
    delete_branch(config, task.branch, repo=task.repo, force=True)
    PreviewStore(config).remove_for_task(task.slug, include_copied=True)
    store.delete_archived(task.slug)
    run_hook(
        config,
        "on_purge",
        slug=task.slug,
        repo=task.repo,
        branch=task.branch,
        worktree=task.worktree,
    )


def resume_archived_task(
    config: OrchardConfig,
    store: TaskStore,
    slug: str,
) -> tuple[TaskRecord, bool]:
    """Re-create an archived task's worktree on its saved branch and resume its agent session."""
    if store.get(slug) is not None:
        raise ValueError(f"Task {slug!r} is already active.")
    archived = store.get_archived(slug)
    if archived is None:
        raise KeyError(f"No archived task {slug!r}.")

    wt_path, branch = create_ephemeral_worktree(
        config,
        archived.slug,
        repo=archived.repo,
        branch=archived.branch,
        preferred_path=Path(archived.worktree) if archived.worktree else None,
    )
    restored_wip = restore_archive_wip_ref(config, archived.slug, wt_path, repo=archived.repo)
    resume = True
    conv_id = archived.conversation_id
    prior_cid = archived.prior_conversation_id
    pending_prompt = archived.pending_prompt
    if pending_prompt:
        resume = False
        conv_id = ""
        from orchard.transfer import lookup_prior_conversation_id

        prior_cid = lookup_prior_conversation_id(archived.agent, wt_path)
    elif archived.agent == "agy" and not conv_id:
        slot_cid = lookup_agy_conversation_id(wt_path)
        if archived.prior_conversation_id or slot_cid:
            resume = False
            prior_cid = slot_cid
    session = spawn_agent_tmux(
        config,
        slug=archived.slug,
        agent=archived.agent,
        branch=branch,
        worktree=wt_path,
        repo=archived.repo,
        prompt="" if resume else (pending_prompt or archived.prompt),
        resume=resume,
        conversation_id=conv_id,
    )
    restored = store.restore_from_archive(archived.slug)
    restored.worktree = str(wt_path)
    restored.branch = branch
    restored.tmux_session = session
    restored.prior_conversation_id = prior_cid
    restored.pending_prompt = ""
    if restored_wip:
        restored.message = "Resumed from archive (WIP restored)"
    elif not resume:
        restored.message = "Restarted from archive"
    store.save(restored)
    run_hook(
        config,
        "on_resume",
        slug=restored.slug,
        repo=restored.repo,
        branch=restored.branch,
        worktree=wt_path,
        status=restored.status,
    )
    return restored, restored_wip


def revive_dead_task(
    config: OrchardConfig,
    store: TaskStore,
    task: TaskRecord,
) -> TaskRecord:
    """Restart a dead tmux session for an active task in-place, resuming its conversation."""
    if tmux_session_exists(task.tmux_session):
        return task

    orig_wt = Path(task.worktree)
    conv_id = task.conversation_id
    pending_prompt = task.pending_prompt
    resume = not bool(pending_prompt)
    if pending_prompt:
        conv_id = ""
    elif task.agent == "agy" and not conv_id:
        found = lookup_agy_conversation_id(orig_wt)
        if found and found != task.prior_conversation_id:
            conv_id = found
            task.conversation_id = found
        elif task.prior_conversation_id and found == task.prior_conversation_id:
            resume = False

    wt_path = orig_wt
    branch = task.branch
    if not wt_path.exists():
        preferred = wt_path if wt_path.parent == config.paths.worktrees_dir else None
        wt_path, branch = create_ephemeral_worktree(
            config,
            task.slug,
            repo=task.repo,
            branch=task.branch,
            preferred_path=preferred,
        )
        if task.agent == "agy" and not conv_id and wt_path != orig_wt:
            new_slot_cid = lookup_agy_conversation_id(wt_path)
            if new_slot_cid:
                resume = False
                task.prior_conversation_id = new_slot_cid

    if pending_prompt:
        from orchard.transfer import lookup_prior_conversation_id

        task.prior_conversation_id = lookup_prior_conversation_id(task.agent, wt_path)

    session = spawn_agent_tmux(
        config,
        slug=task.slug,
        agent=task.agent,
        branch=branch,
        worktree=wt_path,
        repo=task.repo,
        prompt="" if resume else (pending_prompt or task.prompt),
        resume=resume,
        conversation_id=conv_id,
    )
    task.worktree = str(wt_path)
    task.branch = branch
    task.tmux_session = session
    task.pending_prompt = ""
    task.status = STATUS_RUNNING
    if (
        not task.message
        or task.message == "tmux session exited"
        or task.message.startswith("Agent exited")
        or task.message in AUTO_MESSAGES
    ):
        task.message = "Resumed dead session" if resume else "Restarted dead session"
    store.save(task)
    return task
