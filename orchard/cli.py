"""CLI entrypoint for Orchard (`orchard`)."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.table import Table

from orchard import __version__
from orchard.agents import (
    AgentError,
    attach_tmux,
    lookup_agy_conversation_id,
    spawn_agent_tmux,
    tmux_session_exists,
)
from orchard.broker import STANDARD, URGENT, BrokerError, PoolBroker, run_command_in_pool
from orchard.config import OrchardConfig, add_repo_to_config, load_config
from orchard.contexts import (
    ContextError,
    create_context,
    get_current_context_name,
    list_contexts,
    remove_context,
    set_current_context_name,
)
from orchard.hooks import run_action, run_hook
from orchard.lifecycle import (
    archive_task,
    purge_active_task,
    purge_archived_task,
    resume_archived_task,
    revive_dead_task,
)
from orchard.previews import PreviewError, PreviewStore, is_server_listening
from orchard.reaper import poll_agent_activity, reap_all
from orchard.tasks import (
    STATUS_RUNNING,
    VALID_STATUSES,
    TaskRecord,
    TaskStore,
    filter_tasks,
    sanitize_slug,
)
from orchard.worktree import WorktreeError, create_ephemeral_worktree, is_first_time_slot

console = Console()


# --- Context management commands (do not require an existing config.toml) ---


def _cmd_init(args: argparse.Namespace) -> int:
    ctx_name = args.name or args.context or "default"
    repo_path = Path(args.repo).expanduser() if args.repo else None
    try:
        cfg_path = create_context(
            ctx_name,
            repo_name=args.repo_name,
            repo_path=repo_path,
            default_agent=args.agent,
            base_ref=args.base_ref,
            mobile_port=args.port,
            set_current=not args.no_use,
            overwrite=args.force,
        )
    except ContextError as exc:
        console.print(f"[red]{exc}[/]")
        return 1
    cfg = load_config(cfg_path)
    console.print(
        f"[green]Initialized context [bold]{cfg.context}[/bold][/]\n"
        f"  config:      {cfg.config_path}\n"
        f"  state:       {cfg.paths.state_dir}\n"
        f"  worktrees:   {cfg.paths.worktrees_dir}\n"
        f"  tmux prefix: {cfg.tmux_prefix}*\n"
        f"  mobile port: {cfg.mobile.port} (previews: {cfg.mobile.effective_preview_port})"
    )
    if not cfg.repos:
        console.print(
            "\nNext: register a git repo with "
            f"[bold]orchard -c {cfg.context} repo add <name> <path>[/bold]"
        )
    return 0


def _cmd_context(args: argparse.Namespace) -> int:
    sub = args.context_cmd
    if sub in (None, "list", "ls"):
        ctxs = list_contexts()
        if not ctxs:
            console.print(
                "[dim]No contexts configured yet. Run `orchard init <name>` to create one.[/]"
            )
            return 0
        table = Table(title="Orchard Contexts", header_style="bold cyan")
        table.add_column("Context", style="bold")
        table.add_column("Active")
        table.add_column("Repos", justify="right")
        table.add_column("Mobile Port", justify="right")
        table.add_column("Config Path", style="dim")
        for c in ctxs:
            table.add_row(
                c.name,
                "[green]*[/]" if c.is_current else "",
                str(c.repo_count),
                f"{c.mobile_port}/{c.mobile_port + 1}",
                str(c.config_path),
            )
        console.print(table)
        return 0

    if sub == "create":
        return _cmd_init(args)

    if sub == "use":
        try:
            active = set_current_context_name(args.name)
        except ContextError as exc:
            console.print(f"[red]{exc}[/]")
            return 1
        console.print(f"[green]Switched default context to [bold]{active}[/bold].[/]")
        return 0

    if sub == "show":
        try:
            cfg = load_config(args.config, context=args.context)
        except (FileNotFoundError, ContextError) as exc:
            console.print(f"[yellow]{exc}[/]")
            return 1
        console.print(
            f"[bold cyan]Context:[/]     {cfg.context}"
            f"{' (default)' if cfg.context == get_current_context_name() else ''}\n"
            f"[bold cyan]Config:[/]      {cfg.config_path}\n"
            f"[bold cyan]Local cfg:[/]   {cfg.local_config_path or '(none)'}\n"
            f"[bold cyan]State dir:[/]   {cfg.paths.state_dir}\n"
            f"[bold cyan]Worktrees:[/]   {cfg.paths.worktrees_dir}\n"
            f"[bold cyan]tmux prefix:[/] {cfg.tmux_prefix}*\n"
            f"[bold cyan]Mobile port:[/] {cfg.mobile.port} "
            f"(previews: {cfg.mobile.effective_preview_port})\n"
            f"[bold cyan]Repos:[/]       {', '.join(cfg.repo_names()) or '(none)'}"
        )
        return 0

    if sub == "rm":
        try:
            cfg = load_config(context=args.name)
            active_tasks = TaskStore(cfg).list_all()
            if active_tasks and not args.force:
                console.print(
                    f"[red]Context {args.name!r} still has {len(active_tasks)} active task(s). "
                    "Archive/remove them first or pass --force.[/]"
                )
                return 1
        except (FileNotFoundError, ContextError):
            pass
        if remove_context(args.name):
            console.print(f"[green]Removed context {args.name!r}.[/]")
            return 0
        console.print(f"[yellow]Context {args.name!r} not found.[/]")
        return 1

    return 1


# --- Task lifecycle commands ---


def _cmd_spawn(config: OrchardConfig, args: argparse.Namespace) -> int:
    try:
        slug = sanitize_slug(args.slug)
    except ValueError as exc:
        console.print(f"[red]{exc}[/]")
        return 1

    store = TaskStore(config)
    if store.get(slug) is not None:
        console.print(f"[red]Task {slug!r} already exists. Attach with `orchard attach {slug}`.[/]")
        return 1
    if store.get_archived(slug) is not None:
        console.print(
            f"[red]Task {slug!r} exists in archive. "
            f"Resume it with `orchard resume {slug}` or purge with `orchard rm {slug} --purge`.[/]"
        )
        return 1

    agent = args.agent or config.defaults.agent
    try:
        repo_cfg = config.repo_config(args.repo)
    except KeyError as exc:
        console.print(f"[red]{exc}[/]")
        return 1

    prompt = " ".join(args.prompt).strip()
    try:
        wt_path, branch = create_ephemeral_worktree(
            config,
            slug,
            repo=repo_cfg.name,
            base_ref=args.base,
            branch=args.branch,
            fetch=args.fetch,
        )
        prior_cid = lookup_agy_conversation_id(wt_path) if agent == "agy" else ""
        first_slot = is_first_time_slot(config, wt_path)
        session = spawn_agent_tmux(
            config,
            slug=slug,
            agent=agent,
            branch=branch,
            worktree=wt_path,
            repo=repo_cfg.name,
            prompt=prompt,
        )
    except (WorktreeError, AgentError) as exc:
        console.print(f"[red]{exc}[/]")
        return 1

    task = TaskRecord(
        slug=slug,
        agent=agent,
        branch=branch,
        worktree=str(wt_path),
        tmux_session=session,
        prompt=prompt,
        repo=repo_cfg.name,
        status=STATUS_RUNNING,
        message="Starting up" + (" (first-time slot)" if first_slot else ""),
        prior_conversation_id=prior_cid,
    )
    store.save(task)
    run_hook(
        config,
        "on_spawn",
        slug=slug,
        repo=repo_cfg.name,
        branch=branch,
        worktree=wt_path,
        status=task.status,
    )

    console.print(
        f"[green]Spawned[/] [bold]{slug}[/] ({agent} on {repo_cfg.name} · {branch})\n"
        f"  worktree: {wt_path}\n"
        f"  tmux:     {session}"
    )
    if args.attach:
        return attach_tmux(
            session,
            title=f"{config.context}:{slug}",
            config_path=config.config_path,
            context=config.context,
        )
    return 0


def _cmd_inbox(config: OrchardConfig, args: argparse.Namespace) -> int:
    from orchard.notify import build_tasks_table

    poll_agent_activity(config)
    store = TaskStore(config)
    tasks = store.list_all()
    if args.attention:
        tasks = [t for t in tasks if t.needs_attention]
    console.print(build_tasks_table(tasks, time.time()))
    return 0


def _cmd_attach(config: OrchardConfig, args: argparse.Namespace) -> int:
    store = TaskStore(config)
    task = store.get(args.slug)
    if task is None:
        if store.get_archived(args.slug) is not None:
            console.print(
                f"[yellow]Task {args.slug!r} is archived. "
                f"Run `orchard resume {args.slug} --attach` to restore it.[/]"
            )
            return 1
        console.print(f"[red]Unknown task {args.slug!r}.[/]")
        return 1

    if not tmux_session_exists(task.tmux_session):
        console.print(f"[cyan]Session {task.tmux_session!r} is not running; reviving...[/]")
        try:
            task = revive_dead_task(config, store, task)
        except (WorktreeError, AgentError) as exc:
            console.print(f"[red]Failed to revive task: {exc}[/]")
            return 1

    try:
        return attach_tmux(
            task.tmux_session,
            title=f"{config.context}:{task.slug}",
            config_path=config.config_path,
            context=config.context,
        )
    except AgentError as exc:
        console.print(f"[red]{exc}[/]")
        return 1


def _cmd_rm(config: OrchardConfig, args: argparse.Namespace) -> int:
    store = TaskStore(config)
    broker = PoolBroker(config)
    task = store.get(args.slug)

    if task is None:
        archived = store.get_archived(args.slug)
        if archived is not None:
            if not args.purge:
                console.print(
                    f"[yellow]Task {args.slug!r} is already archived. "
                    f"Pass --purge to permanently delete it.[/]"
                )
                return 0
            purge_archived_task(config, store, archived)
            console.print(f"[green]Permanently purged archived task {args.slug!r}.[/]")
            return 0
        console.print(f"[red]Unknown task {args.slug!r}.[/]")
        return 1

    try:
        if args.purge:
            purge_active_task(
                config,
                store,
                broker,
                task,
                force=args.force,
                keep_branch=args.keep_branch,
            )
            console.print(f"[green]Permanently purged task {task.slug!r}.[/]")
            return 0
        archived, saved_wip = archive_task(config, store, broker, task, force=args.force)
    except WorktreeError as exc:
        console.print(f"[red]{exc}[/]\nPass [bold]--force[/bold] if there are untracked files.")
        return 1

    wip_note = " (uncommitted WIP preserved)" if saved_wip else ""
    console.print(
        f"[green]Archived task {archived.slug!r}[/]{wip_note}. "
        f"Resume anytime with `orchard resume {archived.slug}`."
    )
    return 0


def _cmd_archive(config: OrchardConfig, args: argparse.Namespace) -> int:
    from orchard.notify import build_archive_table

    store = TaskStore(config)
    tasks = store.list_archived()
    query = " ".join(args.query).strip()
    if query:
        tasks = filter_tasks(tasks, query)
    console.print(build_archive_table(tasks, time.time(), query=query))
    return 0


def _cmd_resume(config: OrchardConfig, args: argparse.Namespace) -> int:
    store = TaskStore(config)
    try:
        restored, restored_wip = resume_archived_task(config, store, args.slug)
    except (KeyError, ValueError, WorktreeError, AgentError) as exc:
        console.print(f"[red]{exc}[/]")
        return 1

    wip_note = " (WIP restored)" if restored_wip else ""
    console.print(
        f"[green]Resumed {restored.slug!r}[/]{wip_note} in {restored.worktree} "
        f"(tmux: {restored.tmux_session})"
    )
    if args.attach:
        return attach_tmux(
            restored.tmux_session,
            title=f"{config.context}:{restored.slug}",
            config_path=config.config_path,
            context=config.context,
        )
    return 0


def _cmd_notify(config: OrchardConfig, args: argparse.Namespace) -> int:
    from orchard.notify import notify_for_status

    slug = args.task or os.environ.get("ORCHARD_TASK", "").strip()
    if not slug:
        console.print(
            "[red]No task specified (pass --task <slug> or run inside an agent shell).[/]"
        )
        return 1

    store = TaskStore(config)
    existing = store.get(slug)
    if existing is None:
        if not args.quiet:
            console.print(f"[yellow]Task {slug!r} not found (may have been archived/removed).[/]")
        return 0 if args.if_running else 1

    if args.if_running and existing.status != STATUS_RUNNING:
        return 0

    msg = " ".join(args.message).strip()
    try:
        updated = store.update_status(slug, args.status, msg)
    except (ValueError, KeyError) as exc:
        console.print(f"[red]{exc}[/]")
        return 1

    notify_for_status(updated, config=config, quiet=args.quiet)
    if not args.quiet:
        console.print(
            f"[cyan]{updated.slug}[/] -> [bold]{updated.status}[/]" + (f": {msg}" if msg else "")
        )
    return 0


def _cmd_action(config: OrchardConfig, args: argparse.Namespace) -> int:
    if args.action_name == "list" and not args.slug:
        if not config.actions:
            console.print("[dim]No custom [actions.*] configured.[/]")
            return 0
        table = Table(title=f"Configured Actions [{config.context}]", header_style="bold cyan")
        table.add_column("Name", style="bold")
        table.add_column("Label")
        table.add_column("Pool")
        table.add_column("Detach")
        table.add_column("Command", style="dim")
        for a in config.actions.values():
            table.add_row(a.name, a.label, a.pool or "-", "yes" if a.detach else "no", a.command)
        console.print(table)
        return 0

    if args.action_name not in config.actions:
        known = ", ".join(sorted(config.actions)) or "(none)"
        console.print(f"[red]Unknown action {args.action_name!r}. Known actions: {known}[/]")
        return 1

    action = config.actions[args.action_name]
    slug = args.slug or os.environ.get("ORCHARD_TASK", "").strip()
    task = TaskStore(config).get(slug) if slug else None
    wt = Path(task.worktree) if task else Path.cwd()
    repo = task.repo if task else ""
    branch = task.branch if task else ""

    if action.pool:
        try:
            return run_command_in_pool(
                config,
                action.pool,
                ["bash", "-lc", action.command],
                holder=slug or f"action:{action.name}",
                cwd=wt,
            )
        except (BrokerError, KeyError) as exc:
            console.print(f"[red]{exc}[/]")
            return 1

    return run_action(config, action, slug=slug, repo=repo, branch=branch, worktree=wt)


# --- TUI, Mobile, Previews, Clipboard ---


def _cmd_tui(config: OrchardConfig, args: argparse.Namespace) -> int:
    from orchard.notify import run_tui

    mobile_enabled: bool | None = None
    if args.mobile:
        mobile_enabled = True
    elif args.no_mobile:
        mobile_enabled = False

    run_tui(
        config,
        refresh_seconds=args.refresh,
        include_remote=not args.no_remote,
        mobile=mobile_enabled,
        mobile_host=args.mobile_host,
        mobile_port=args.mobile_port,
    )
    return 0


def _cmd_mobile(config: OrchardConfig, args: argparse.Namespace) -> int:
    from orchard.mobile import (
        MobileServerError,
        install_mobile_service,
        resolve_bind_target,
        run_mobile_server,
    )

    sub = args.mobile_cmd or "serve"
    host_override = getattr(args, "host", None)
    port_override = getattr(args, "port", None)
    port = port_override if port_override is not None else config.mobile.port

    if sub == "url":
        try:
            bind_ip, info = resolve_bind_target(host_override or config.mobile.host)
        except MobileServerError as exc:
            console.print(f"[red]{exc}[/]")
            return 1
        display_host = info.dns_name if (info and info.dns_name) else bind_ip
        console.print(f"http://{display_host}:{port}")
        return 0

    if sub == "install-service":
        try:
            _path, msg = install_mobile_service(
                config,
                host=host_override,
                port=port_override,
                enable=not getattr(args, "no_enable", False),
            )
        except (MobileServerError, RuntimeError) as exc:
            console.print(f"[red]{exc}[/]")
            return 1
        console.print(f"[green]{msg}[/]")
        return 0

    token = getattr(args, "token", None)
    if getattr(args, "random_token", False) and not token:
        token = secrets.token_urlsafe(24)

    try:
        return run_mobile_server(
            config,
            host=host_override,
            port=port_override,
            token=token,
            refresh_seconds=getattr(args, "refresh", 2.0),
            include_remote=not getattr(args, "no_remote", False),
        )
    except MobileServerError as exc:
        console.print(f"[red]{exc}[/]")
        return 1


def _preview_base_url(
    config: OrchardConfig, *, host_override: str | None = None, port_override: int | None = None
) -> tuple[str, str, int]:
    from orchard.mobile import MobileServerError, resolve_bind_target

    preview_port = (
        port_override + 1 if port_override is not None else config.mobile.effective_preview_port
    )
    try:
        bind_ip, info = resolve_bind_target(host_override or config.mobile.host)
        display_host = info.dns_name if (info and info.dns_name) else bind_ip
    except MobileServerError:
        display_host = "127.0.0.1"
        bind_ip = "127.0.0.1"
    return f"http://{display_host}:{preview_port}", bind_ip, preview_port


def _cmd_preview(config: OrchardConfig, args: argparse.Namespace) -> int:
    store = PreviewStore(config)
    sub = args.preview_cmd

    if sub in ("ls", "list"):
        recs = store.list()
        base_url, _, _ = _preview_base_url(config, host_override=args.host, port_override=args.port)
        if not recs:
            console.print("[dim]No previews registered.[/]")
            return 0
        table = Table(title=f"Orchard Previews [{config.context}]", header_style="bold cyan")
        table.add_column("Name", style="bold")
        table.add_column("URL")
        table.add_column("Task")
        table.add_column("Source", style="dim")
        for r in recs:
            table.add_row(r.name, f"{base_url}{r.url_path}", r.task or "-", r.root_dir)
        console.print(table)
        return 0

    if sub == "rm":
        if store.remove(args.name):
            console.print(f"[green]Removed preview {args.name!r}.[/]")
            return 0
        console.print(f"[yellow]Preview {args.name!r} not found.[/]")
        return 1

    if sub == "url":
        base_url, _, _ = _preview_base_url(config, host_override=args.host, port_override=args.port)
        if args.name:
            rec = store.get(args.name)
            if rec is None:
                console.print(f"[red]Preview {args.name!r} not found.[/]")
                return 1
            console.print(f"{base_url}{rec.url_path}")
        else:
            console.print(f"{base_url}/preview/")
        return 0

    # default: add
    task_slug = args.task or os.environ.get("ORCHARD_TASK", "").strip()
    try:
        rec = store.register(
            args.path,
            name=args.name,
            task=task_slug,
            title=args.title or "",
            copy=args.copy,
        )
    except (PreviewError, ValueError) as exc:
        console.print(f"[red]{exc}[/]")
        return 1

    base_url, bind_ip, preview_port = _preview_base_url(
        config, host_override=args.host, port_override=args.port
    )
    url = f"{base_url}{rec.url_path}"
    console.print(url)

    if not is_server_listening(bind_ip, preview_port):
        console.print(
            f"[yellow]Note: preview server not listening on {bind_ip}:{preview_port}. "
            f"Start `orchard -c {config.context} mobile` (or `orchard tui --mobile`).[/]"
        )

    if args.notify is not None and task_slug:
        from orchard.notify import notify_for_status

        tstore = TaskStore(config)
        note = args.notify.strip()
        msg = f"{url} — {note}" if note else url
        if tstore.get(task_slug) is not None:
            updated = tstore.update_status(task_slug, "ready_for_visual", msg)
            notify_for_status(updated, config=config)
    return 0


def _cmd_paste(config: OrchardConfig, args: argparse.Namespace) -> int:
    from orchard.notify import paste_clipboard_content, paste_into_tmux_pane

    text = paste_clipboard_content(
        config,
        prefix=args.prefix or "paste",
        remote_only=args.remote_only,
    )
    ok = paste_into_tmux_pane(
        args.tmux_pane,
        text,
        fallback_send_ctrl_v=args.fallback_send_ctrl_v,
        context=config.context,
    )
    return 0 if ok else 1


# --- Resource pools, repos, stats, reap ---


def _cmd_lease(config: OrchardConfig, args: argparse.Namespace) -> int:
    broker = PoolBroker(config)
    sub = args.lease_cmd

    if sub == "status":
        from orchard.notify import build_pools_table

        console.print(build_pools_table(broker.status()))
        return 0

    if sub == "acquire":
        holder = args.holder or os.environ.get("ORCHARD_TASK") or f"cli-{os.getpid()}"
        try:
            lease = broker.acquire(
                args.pool,
                holder,
                ttl_minutes=args.ttl,
                priority=args.priority,
                wait=not args.no_wait,
                timeout_seconds=args.timeout,
                slot=args.slot,
                track_pid=False,
                note=args.note or "",
            )
        except (BrokerError, KeyError) as exc:
            console.print(f"[red]{exc}[/]")
            return 1
        console.print(f"[green]Acquired slot [bold]{lease.slot}[/bold] in pool {lease.pool!r}[/]")
        return 0

    if sub == "release":
        try:
            ok = broker.release(args.slot, holder=args.holder, force=args.force)
        except BrokerError as exc:
            console.print(f"[red]{exc}[/]")
            return 1
        if ok:
            console.print(f"[green]Released slot {args.slot!r}.[/]")
            return 0
        console.print(f"[yellow]Slot {args.slot!r} was not leased.[/]")
        return 0

    return 1


def _cmd_run(config: OrchardConfig, args: argparse.Namespace) -> int:
    cmd = list(args.cmd)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        console.print("[red]No command provided after `--`.[/]")
        return 1

    holder = args.holder or args.task or os.environ.get("ORCHARD_TASK") or f"run-{os.getpid()}"
    cwd = Path.cwd()
    if args.task:
        task = TaskStore(config).get(args.task)
        if task is not None and Path(task.worktree).is_dir():
            cwd = Path(task.worktree)

    try:
        return run_command_in_pool(
            config,
            args.pool,
            cmd,
            holder=holder,
            cwd=cwd,
            slot=args.slot,
            ttl_minutes=args.ttl,
            priority=args.priority,
            wait=not args.no_wait,
            timeout_seconds=args.timeout,
        )
    except (BrokerError, KeyError) as exc:
        console.print(f"[red]{exc}[/]")
        return 1


def _detect_default_base_ref(repo_path: Path) -> str:
    for candidate in ("origin/main", "origin/master", "main", "master"):
        proc = subprocess.run(
            ["git", "-C", str(repo_path), "rev-parse", "--verify", "--quiet", candidate],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if proc.returncode == 0:
            return candidate
    return "HEAD"


def _default_projects_dir(config: OrchardConfig) -> Path:
    """Infer parent projects directory from existing repos, falling back to ~/projects."""
    if config.defaults.repo and config.defaults.repo in config.repos:
        return config.repos[config.defaults.repo].path.parent
    if config.repos:
        return next(iter(config.repos.values())).path.parent
    return (Path.home() / "projects").resolve()


def _init_git_repository(repo_path: Path, *, name: str) -> None:
    """Create *repo_path* (if needed), run `git init -b main`, and ensure at least one commit."""
    repo_path.mkdir(parents=True, exist_ok=True)
    if not (repo_path / ".git").exists():
        proc = subprocess.run(
            ["git", "init", "-b", "main"],
            cwd=repo_path,
            text=True,
            capture_output=True,
        )
        if proc.returncode != 0:
            raise ValueError(f"git init failed: {proc.stderr.strip()}")
    has_head = subprocess.run(
        ["git", "-C", str(repo_path), "rev-parse", "--verify", "--quiet", "HEAD"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if has_head.returncode != 0:
        readme = repo_path / "README.md"
        if not readme.exists():
            readme.write_text(f"# {name}\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo_path), "add", "-A"], check=False, capture_output=True)
        commit_cmd = [
            "git",
            "-C",
            str(repo_path),
            "commit",
            "--allow-empty",
            "-m",
            "Initial commit",
        ]
        proc = subprocess.run(commit_cmd, text=True, capture_output=True)
        if proc.returncode != 0:
            raise ValueError(f"Initial git commit failed: {proc.stderr.strip()}")


def _cmd_repo(config: OrchardConfig, args: argparse.Namespace) -> int:
    sub = args.repo_cmd or "list"
    if sub == "list":
        if not config.repos:
            console.print("[dim]No repositories registered in this context.[/]")
            return 0
        table = Table(title=f"Repositories [{config.context}]", header_style="bold cyan")
        table.add_column("Name", style="bold")
        table.add_column("Default")
        table.add_column("Base Ref")
        table.add_column("Path")
        for r in config.repos.values():
            table.add_row(
                r.name,
                "[green]*[/]" if r.name == config.defaults.repo else "",
                r.base_ref,
                str(r.path),
            )
        console.print(table)
        return 0

    if sub == "new":
        clean_name = args.name.strip().lower()
        if not clean_name or not all(c.isalnum() or c in "-_" for c in clean_name):
            console.print(
                f"[red]Invalid repo name {args.name!r}; "
                "use lowercase letters, digits, hyphens, or underscores.[/]"
            )
            return 1
        repo_path = (
            Path(args.path).expanduser().resolve()
            if args.path
            else (_default_projects_dir(config) / clean_name).resolve()
        )
        try:
            _init_git_repository(repo_path, name=clean_name)
        except ValueError as exc:
            console.print(f"[red]{exc}[/]")
            return 1

        if args.public or args.private or args.github:
            vis = "--public" if args.public else "--private"
            gh_cmd = [
                "gh",
                "repo",
                "create",
                args.github if isinstance(args.github, str) and args.github else clean_name,
                vis,
                "--source",
                str(repo_path),
                "--remote",
                "origin",
                "--push",
            ]
            if args.description:
                gh_cmd.extend(["--description", args.description])
            proc = subprocess.run(gh_cmd, text=True, capture_output=True)
            if proc.returncode != 0:
                console.print(f"[red]gh repo create failed: {proc.stderr.strip()}[/]")
                return 1
            if proc.stdout.strip():
                console.print(f"[dim]{proc.stdout.strip()}[/]")

        base_ref = args.base_ref or _detect_default_base_ref(repo_path)
        env_local = Path(args.env_local).expanduser() if args.env_local else None
        proto = Path(args.protocol).expanduser() if args.protocol else None
        try:
            added = add_repo_to_config(
                config,
                clean_name,
                repo_path,
                base_ref=base_ref,
                env_local=env_local,
                protocol_prompt=proto,
            )
        except ValueError as exc:
            console.print(f"[red]{exc}[/]")
            return 1
        console.print(
            f"[green]Created & registered repo [bold]{added.name}[/bold] -> "
            f"{added.path} ({added.base_ref})[/]"
        )
        return 0

    if sub == "add":
        repo_path = Path(args.path).expanduser().resolve()
        if getattr(args, "init", False):
            try:
                _init_git_repository(repo_path, name=args.name)
            except ValueError as exc:
                console.print(f"[red]{exc}[/]")
                return 1
        base_ref = args.base_ref or _detect_default_base_ref(repo_path)
        env_local = Path(args.env_local).expanduser() if args.env_local else None
        proto = Path(args.protocol).expanduser() if args.protocol else None
        try:
            added = add_repo_to_config(
                config,
                args.name,
                repo_path,
                base_ref=base_ref,
                env_local=env_local,
                protocol_prompt=proto,
            )
        except ValueError as exc:
            console.print(f"[red]{exc}[/]")
            return 1
        console.print(
            f"[green]Registered repo [bold]{added.name}[/bold] -> "
            f"{added.path} ({added.base_ref})[/]"
        )
        return 0

    return 1


def _cmd_stats(config: OrchardConfig, args: argparse.Namespace) -> int:
    from orchard.notify import (
        build_memory_panel,
        build_pools_table,
        read_local_memory,
        read_remote_hosts_memory,
    )

    local_mem = read_local_memory()
    remote_mems = [] if args.no_remote else read_remote_hosts_memory(config)
    console.print(build_memory_panel(local_mem, remote_mems))
    if config.pools:
        console.print(build_pools_table(PoolBroker(config).status()))
    return 0


def _cmd_reap(config: OrchardConfig, _args: argparse.Namespace) -> int:
    report = reap_all(config)
    console.print(
        f"[green]Reap complete[/] ({config.context}): "
        f"{len(report.reaped_leases)} lease(s), "
        f"{len(report.reaped_waiters)} waiter(s), "
        f"{len(report.stopped_tasks)} stopped task(s), "
        f"{len(report.cleaned_monitor_tasks)} cleaned monitor task(s)."
    )
    return 0


# --- Monitors ---


def _cmd_tick(config: OrchardConfig, args: argparse.Namespace) -> int:
    from orchard.monitors import tick_all_monitors

    if args.monitor and args.monitor not in config.monitors:
        console.print(f"[red]Unknown monitor {args.monitor!r}.[/]")
        return 1

    results, cleaned = tick_all_monitors(
        config,
        only=args.monitor,
        force=args.force,
        dry_run=args.dry_run,
    )
    for st in results:
        console.print(f"[cyan]{st.name}[/] -> {st.status}: {st.last_summary}")
    if cleaned:
        console.print(f"[dim]Cleaned done monitor task(s): {', '.join(cleaned)}[/]")
    return 0


def _cmd_monitors(config: OrchardConfig, args: argparse.Namespace) -> int:
    from orchard.monitors import (
        MON_STATUS_PAUSED,
        MonitorStore,
        install_timer,
        monitor_tmux_session_name,
        run_monitor_once,
        set_monitor_mode,
    )
    from orchard.notify import build_monitors_table

    sub = args.monitors_cmd or "list"
    store = MonitorStore(config)

    if sub == "list":
        items = [(mon, store.get(name)) for name, mon in config.monitors.items()]
        console.print(build_monitors_table(items, time.time()))
        return 0

    if sub == "install-timer":
        _paths, msg = install_timer(config, enable=not args.no_enable)
        console.print(f"[green]{msg}[/]")
        return 0

    name = args.name
    if name not in config.monitors:
        console.print(f"[red]Unknown monitor {name!r}.[/]")
        return 1
    mon = config.monitors[name]

    if sub == "run":
        st = run_monitor_once(config, mon, dry_run=args.dry_run)
        console.print(f"[cyan]{name}[/] -> {st.status}: {st.last_summary}")
        return 0
    if sub == "pause":
        st = store.get(name)
        st.paused = True
        st.status = MON_STATUS_PAUSED
        store.save(st)
        console.print(f"[yellow]Paused monitor {name!r}.[/]")
        return 0
    if sub == "resume":
        st = store.get(name)
        st.paused = False
        st.next_run_at = 0.0
        store.save(st)
        console.print(f"[green]Resumed monitor {name!r}.[/]")
        return 0
    if sub == "mode":
        st = set_monitor_mode(store, name, args.mode)
        console.print(f"[green]Monitor {name!r} mode -> {st.effective_mode(mon)}[/]")
        return 0
    if sub == "reset":
        st = store.get(name)
        st.cooldown_until = 0.0
        st.last_dedup_key = ""
        st.seen_ids = []
        st.spawn_timestamps = []
        store.save(st)
        console.print(f"[green]Reset state/cooldown for monitor {name!r}.[/]")
        return 0
    if sub == "logs":
        for line in store.tail_log(name, lines=args.lines):
            print(line)
        return 0
    if sub == "attach":
        session = monitor_tmux_session_name(config, name)
        if not tmux_session_exists(session):
            console.print(f"[yellow]No live tmux session {session!r} for monitor {name!r}.[/]")
            return 1
        return attach_tmux(
            session,
            title=f"{config.context}:mon:{name}",
            config_path=config.config_path,
            context=config.context,
        )
    return 1


# --- Cross-machine transfer ---


def _cmd_transfer(config: OrchardConfig, args: argparse.Namespace) -> int:
    from orchard.transfer import TransferError, pull_task_from_peer, push_task_to_peer

    if bool(args.peer) == bool(args.from_peer):
        console.print("[red]Specify either `<peer>` (push) or `--from <peer>` (pull).[/]")
        return 1

    try:
        if args.from_peer:
            res = pull_task_from_peer(
                config,
                args.slug,
                args.from_peer,
                target_slug=args.target_slug,
                target_branch=args.branch,
                target_agent=args.agent,
                handoff=args.handoff,
                force=args.force,
                keep_source=args.keep_source,
                purge_source=args.purge_source,
                start_session=not args.no_start,
            )
            console.print(
                f"[green]Pulled {res.slug!r}[/] from {args.from_peer} "
                f"({res.resume_mode} · {res.worktree})"
            )
            if args.attach and res.tmux_session and tmux_session_exists(res.tmux_session):
                return attach_tmux(
                    res.tmux_session,
                    title=f"{config.context}:{res.slug}",
                    config_path=config.config_path,
                    context=config.context,
                )
            return 0

        res = push_task_to_peer(
            config,
            args.slug,
            args.peer,
            target_slug=args.target_slug,
            target_branch=args.branch,
            target_agent=args.agent,
            handoff=args.handoff,
            force=args.force,
            keep_source=args.keep_source,
            purge_source=args.purge_source,
            start_session=not args.no_start,
        )
        console.print(f"[green]Pushed {res.slug!r}[/] to {args.peer} ({res.resume_mode})")
        return 0
    except TransferError as exc:
        console.print(f"[red]{exc}[/]")
        return 1


def _cmd_internal_transfer(config: OrchardConfig, args: argparse.Namespace) -> int:
    from orchard.transfer import (
        TransferError,
        export_task_bundle,
        finalize_exported_task,
        import_task_bundle,
        inspect_task_for_export,
        list_tasks_for_transfer,
        preflight_target,
    )

    cmd = args.command
    if cmd == "_transfer-list":
        try:
            data = list_tasks_for_transfer(config)
        except (TransferError, ValueError, KeyError, OSError) as exc:
            sys.stdout.write(json.dumps({"ok": False, "error": str(exc)}) + "\n")
            return 1
        sys.stdout.write(json.dumps(data) + "\n")
        return 0
    if cmd == "_transfer-inspect":
        try:
            data = inspect_task_for_export(config, args.slug)
        except (TransferError, ValueError, KeyError) as exc:
            sys.stdout.write(json.dumps({"ok": False, "error": str(exc)}) + "\n")
            return 1
        sys.stdout.write(json.dumps(data) + "\n")
        return 0
    if cmd == "_transfer-preflight":
        try:
            data = preflight_target(
                config,
                slug=args.slug,
                repo=args.repo,
                agent=args.agent,
                branch=args.branch or "",
                force=args.force,
            )
        except (TransferError, ValueError, KeyError) as exc:
            sys.stdout.write(json.dumps({"ok": False, "error": str(exc)}) + "\n")
            return 1
        sys.stdout.write(json.dumps(data) + "\n")
        return 0
    if cmd == "_transfer-export":
        try:
            bundle_bytes, _ = export_task_bundle(
                config,
                args.slug,
                force=args.force,
                target_agent=args.agent,
                handoff=args.handoff,
                stage_export_refs=args.stage_refs,
                transfer_id=args.transfer_id or None,
            )
        except (TransferError, ValueError, KeyError) as exc:
            sys.stderr.write(f"{exc}\n")
            return 1
        sys.stdout.buffer.write(bundle_bytes)
        sys.stdout.buffer.flush()
        return 0
    if cmd == "_transfer-import":
        try:
            bundle_bytes = (
                Path(args.bundle).read_bytes() if args.bundle else sys.stdin.buffer.read()
            )
            result = import_task_bundle(
                config,
                bundle_bytes,
                peer_name=args.peer_name or "",
                direction=args.direction or "push",
                target_slug_override=args.slug,
                target_branch_override=args.branch,
                target_agent_override=args.agent,
                handoff=args.handoff,
                force=args.force,
                start_session=not args.no_start,
            )
        except (TransferError, WorktreeError, AgentError, ValueError, KeyError, OSError) as exc:
            sys.stdout.write(json.dumps({"ok": False, "error": str(exc)}) + "\n")
            return 1
        sys.stdout.write(json.dumps(result.to_dict()) + "\n")
        return 0
    if cmd == "_transfer-finalize":
        try:
            data = finalize_exported_task(
                config,
                args.slug,
                to_label=args.to or "remote",
                transfer_id=args.transfer_id or "",
                keep_source=args.keep_source,
                purge_source=args.purge_source,
                cleanup_only=args.cleanup_only,
            )
        except (TransferError, WorktreeError, ValueError, KeyError) as exc:
            sys.stdout.write(json.dumps({"ok": False, "error": str(exc)}) + "\n")
            return 1
        sys.stdout.write(json.dumps(data) + "\n")
        return 0
    return 1


# --- Argument parser ---


def _normalize_argv(argv: list[str]) -> list[str]:
    """Allow shorthand `orchard preview <path>` -> `orchard preview add <path>`."""
    out = list(argv)
    idx = 0
    while idx < len(out):
        tok = out[idx]
        if tok in ("-c", "--context", "--config") and idx + 1 < len(out):
            idx += 2
            continue
        if tok.startswith(("--context=", "--config=")):
            idx += 1
            continue
        if tok == "preview":
            nxt = out[idx + 1] if idx + 1 < len(out) else ""
            if nxt and nxt not in ("add", "ls", "list", "rm", "url", "-h", "--help"):
                out.insert(idx + 1, "add")
            break
        break
    return out


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="orchard",
        description="Multi-context, resource-aware multi-agent git worktree orchestrator",
    )
    p.add_argument("--version", action="version", version=f"orchard {__version__}")
    p.add_argument(
        "-c",
        "--context",
        default=None,
        help="Named Orchard context (overrides $ORCHARD_CONTEXT and current default)",
    )
    p.add_argument(
        "--config",
        default=None,
        help="Explicit path to a config.toml file (overrides $ORCHARD_CONFIG and --context)",
    )

    sub = p.add_subparsers(dest="command", required=True)

    # init
    sp_init = sub.add_parser("init", help="Initialize a new Orchard context")
    sp_init.add_argument("name", nargs="?", default=None, help="Context name (default: 'default')")
    sp_init.add_argument("--repo", default=None, help="Path to an initial git repository")
    sp_init.add_argument("--repo-name", default=None, help="Alias for the initial repo")
    sp_init.add_argument("--agent", default="claude", help="Default agent (claude | codex | agy)")
    sp_init.add_argument("--base-ref", default="origin/main", help="Default git base ref")
    sp_init.add_argument("--port", type=int, default=None, help="Explicit mobile server port")
    sp_init.add_argument("--no-use", action="store_true", help="Do not switch default context")
    sp_init.add_argument("--force", action="store_true", help="Overwrite existing context config")

    # context
    sp_ctx = sub.add_parser("context", aliases=["ctx"], help="Manage isolated Orchard contexts")
    ctx_sub = sp_ctx.add_subparsers(dest="context_cmd")
    ctx_sub.add_parser("list", aliases=["ls"], help="List configured contexts")
    sp_ctx_create = ctx_sub.add_parser("create", help="Create a new isolated context")
    sp_ctx_create.add_argument("name", help="Context name (e.g. personal, work)")
    sp_ctx_create.add_argument("--repo", default=None, help="Path to an initial git repository")
    sp_ctx_create.add_argument("--repo-name", default=None, help="Alias for the initial repo")
    sp_ctx_create.add_argument("--agent", default="claude", help="Default agent")
    sp_ctx_create.add_argument("--base-ref", default="origin/main", help="Default git base ref")
    sp_ctx_create.add_argument("--port", type=int, default=None, help="Explicit mobile server port")
    sp_ctx_create.add_argument(
        "--no-use", action="store_true", help="Do not switch default context"
    )
    sp_ctx_create.add_argument("--force", action="store_true", help="Overwrite existing context")
    sp_ctx_use = ctx_sub.add_parser("use", help="Set the default context")
    sp_ctx_use.add_argument("name", help="Context name")
    ctx_sub.add_parser("show", help="Show resolved paths and namespace for the active context")
    sp_ctx_rm = ctx_sub.add_parser("rm", help="Remove a context configuration")
    sp_ctx_rm.add_argument("name", help="Context name")
    sp_ctx_rm.add_argument("--force", action="store_true", help="Remove even with active tasks")

    # spawn
    sp_spawn = sub.add_parser("spawn", help="Spawn an ephemeral worktree + agent session")
    sp_spawn.add_argument("slug", help="Task slug (e.g. fix-auth-retry)")
    sp_spawn.add_argument("prompt", nargs="*", help="Initial prompt for the agent")
    sp_spawn.add_argument("--repo", default=None, help="Registered repository name")
    sp_spawn.add_argument(
        "--agent", default=None, help="Agent name (claude | codex | agy | custom)"
    )
    sp_spawn.add_argument("--base", default=None, help="Git base ref")
    sp_spawn.add_argument("--branch", default=None, help="Explicit branch name")
    sp_spawn.add_argument("--fetch", action="store_true", help="Run git fetch origin first")
    sp_spawn.add_argument(
        "--attach", action="store_true", help="Attach to tmux session immediately"
    )

    # inbox / ls
    sp_inbox = sub.add_parser("inbox", aliases=["ls"], help="Show active tasks and attention state")
    sp_inbox.add_argument(
        "--attention", action="store_true", help="Only show tasks needing attention"
    )

    # attach
    sp_attach = sub.add_parser("attach", help="Attach to a task's tmux session (auto-revives dead)")
    sp_attach.add_argument("slug", help="Task slug")

    # rm
    sp_rm = sub.add_parser("rm", help="Archive a task (or --purge to delete permanently)")
    sp_rm.add_argument("slug", help="Task slug")
    sp_rm.add_argument("--force", action="store_true", help="Force worktree removal")
    sp_rm.add_argument("--purge", action="store_true", help="Permanently delete without archiving")
    sp_rm.add_argument("--keep-branch", action="store_true", help="Keep git branch when purging")

    # archive
    sp_arch = sub.add_parser("archive", help="List or search archived tasks")
    sp_arch.add_argument("query", nargs="*", help="Optional search terms")

    # resume
    sp_res = sub.add_parser("resume", help="Restore an archived task's worktree, WIP & session")
    sp_res.add_argument("slug", help="Archived task slug")
    sp_res.add_argument("--attach", action="store_true", help="Attach immediately after resume")

    # notify
    sp_not = sub.add_parser("notify", help="Update task status (called by agents/hooks)")
    sp_not.add_argument("status", choices=VALID_STATUSES)
    sp_not.add_argument("message", nargs="*")
    sp_not.add_argument("--task", default=None, help="Task slug (defaults to $ORCHARD_TASK)")
    sp_not.add_argument("--quiet", action="store_true")
    sp_not.add_argument("--if-running", action="store_true")

    # action
    sp_act = sub.add_parser("action", help="Run a configured [actions.<name>] command for a task")
    sp_act.add_argument("action_name", help="Action name (or 'list')")
    sp_act.add_argument(
        "slug", nargs="?", default=None, help="Task slug (defaults to $ORCHARD_TASK)"
    )

    # tui
    sp_tui = sub.add_parser("tui", help="Open the live attention TUI")
    sp_tui.add_argument("--refresh", type=float, default=2.0)
    sp_tui.add_argument("--no-remote", action="store_true", help="Skip remote host RAM/disk checks")
    sp_tui.add_argument("--mobile", action="store_true", help="Also start the Tailscale mobile PWA")
    sp_tui.add_argument("--no-mobile", action="store_true", help="Disable auto-start mobile PWA")
    sp_tui.add_argument("--mobile-host", default=None)
    sp_tui.add_argument("--mobile-port", type=int, default=None)

    # mobile
    sp_mob = sub.add_parser("mobile", help="Tailscale mobile web client & preview server")
    mob_sub = sp_mob.add_subparsers(dest="mobile_cmd")
    sp_mob_serve = mob_sub.add_parser("serve", help="Run mobile web server in foreground")
    for target_p in (sp_mob, sp_mob_serve):
        target_p.add_argument("--host", default=None)
        target_p.add_argument("--port", type=int, default=None)
        target_p.add_argument("--refresh", type=float, default=2.0)
        target_p.add_argument("--no-remote", action="store_true")
        target_p.add_argument("--token", default=None)
        target_p.add_argument("--random-token", action="store_true")
    sp_mob_url = mob_sub.add_parser("url", help="Print resolved mobile URL")
    sp_mob_url.add_argument("--host", default=None)
    sp_mob_url.add_argument("--port", type=int, default=None)
    sp_mob_inst = mob_sub.add_parser(
        "install-service", help="Install user service (systemd/launchd)"
    )
    sp_mob_inst.add_argument("--host", default=None)
    sp_mob_inst.add_argument("--port", type=int, default=None)
    sp_mob_inst.add_argument("--no-enable", action="store_true")

    # preview
    sp_prev = sub.add_parser("preview", help="Publish static HTML/image previews over Tailscale")
    prev_sub = sp_prev.add_subparsers(dest="preview_cmd", required=True)
    sp_prev_add = prev_sub.add_parser("add", help="Register a file or directory as a preview")
    sp_prev_add.add_argument("path")
    sp_prev_add.add_argument("--name", default=None)
    sp_prev_add.add_argument("--title", default=None)
    sp_prev_add.add_argument("--task", default=None)
    sp_prev_add.add_argument("--copy", action="store_true")
    sp_prev_add.add_argument("--notify", nargs="?", const="", default=None)
    sp_prev_add.add_argument("--host", default=None)
    sp_prev_add.add_argument("--port", type=int, default=None)
    sp_prev_ls = prev_sub.add_parser("ls", aliases=["list"], help="List active previews")
    sp_prev_ls.add_argument("--host", default=None)
    sp_prev_ls.add_argument("--port", type=int, default=None)
    sp_prev_rm = prev_sub.add_parser("rm", help="Remove a preview")
    sp_prev_rm.add_argument("name")
    sp_prev_url = prev_sub.add_parser("url", help="Print preview URL")
    sp_prev_url.add_argument("name", nargs="?", default=None)
    sp_prev_url.add_argument("--host", default=None)
    sp_prev_url.add_argument("--port", type=int, default=None)

    # paste
    sp_paste = sub.add_parser("paste", help="Paste clipboard text/screenshot into a tmux pane")
    sp_paste.add_argument("--tmux-pane", required=True)
    sp_paste.add_argument("--remote-only", action="store_true")
    sp_paste.add_argument("--fallback-send-ctrl-v", action="store_true")
    sp_paste.add_argument("--prefix", default="")

    # lease
    sp_lease = sub.add_parser("lease", help="Inspect or manage resource pool leases")
    lease_sub = sp_lease.add_subparsers(dest="lease_cmd", required=True)
    lease_sub.add_parser("status", help="Show pools, leases, and waiters")
    sp_la = lease_sub.add_parser("acquire", help="Acquire a lease manually")
    sp_la.add_argument("pool")
    sp_la.add_argument("--slot", default=None)
    sp_la.add_argument("--holder", default=None)
    sp_la.add_argument("--ttl", type=int, default=None)
    sp_la.add_argument("--priority", choices=(STANDARD, URGENT), default=STANDARD)
    sp_la.add_argument("--no-wait", action="store_true")
    sp_la.add_argument("--timeout", type=float, default=None)
    sp_la.add_argument("--note", default="")
    sp_lr = lease_sub.add_parser("release", help="Release a leased slot")
    sp_lr.add_argument("slot")
    sp_lr.add_argument("--holder", default=None)
    sp_lr.add_argument("--force", action="store_true")

    # run
    sp_run = sub.add_parser("run", help="Run a command inside a leased resource pool slot")
    sp_run.add_argument("--pool", required=True)
    sp_run.add_argument("--slot", default=None)
    sp_run.add_argument("--task", default=None)
    sp_run.add_argument("--holder", default=None)
    sp_run.add_argument("--ttl", type=int, default=None)
    sp_run.add_argument("--priority", choices=(STANDARD, URGENT), default=STANDARD)
    sp_run.add_argument("--no-wait", action="store_true")
    sp_run.add_argument("--timeout", type=float, default=None)
    sp_run.add_argument("cmd", nargs=argparse.REMAINDER)

    # repo
    sp_repo = sub.add_parser("repo", help="List, create, or register git repositories")
    repo_sub = sp_repo.add_subparsers(dest="repo_cmd")
    repo_sub.add_parser("list", help="List registered repositories")
    sp_rn = repo_sub.add_parser("new", help="Create, git-init, and register a new repository")
    sp_rn.add_argument("name", help="Repository name (e.g. my-app)")
    sp_rn.add_argument(
        "path", nargs="?", default=None, help="Target directory (default: ~/projects/<name>)"
    )
    sp_rn.add_argument("--base-ref", default=None)
    sp_rn.add_argument("--env-local", default=None)
    sp_rn.add_argument("--protocol", default=None)
    sp_rn.add_argument(
        "--private", action="store_true", help="Also create a private GitHub repo via gh"
    )
    sp_rn.add_argument(
        "--public", action="store_true", help="Also create a public GitHub repo via gh"
    )
    sp_rn.add_argument(
        "--github",
        nargs="?",
        const="",
        default=None,
        help="Create GitHub repo (optional owner/name)",
    )
    sp_rn.add_argument("--description", default="", help="GitHub repository description")
    sp_ra = repo_sub.add_parser("add", help="Register a local git repository")
    sp_ra.add_argument("name")
    sp_ra.add_argument("path")
    sp_ra.add_argument("--init", action="store_true", help="Initialize git repo if missing")
    sp_ra.add_argument("--base-ref", default=None)
    sp_ra.add_argument("--env-local", default=None)
    sp_ra.add_argument("--protocol", default=None)

    # stats & reap
    sp_stats = sub.add_parser("stats", help="Show host RAM/disk and pool leases")
    sp_stats.add_argument("--no-remote", action="store_true")
    sub.add_parser("reap", help="Reap expired leases, dead sessions, and done monitor tasks")

    # tick & monitors
    sp_tick = sub.add_parser("tick", help="Run due periodic monitors")
    sp_tick.add_argument("--monitor", default=None)
    sp_tick.add_argument("--force", action="store_true")
    sp_tick.add_argument("--dry-run", action="store_true")

    sp_mon = sub.add_parser("monitors", help="Manage always-on periodic monitors")
    mon_sub = sp_mon.add_subparsers(dest="monitors_cmd")
    mon_sub.add_parser("list", help="List configured monitors")
    sp_mr = mon_sub.add_parser("run", help="Run a monitor immediately")
    sp_mr.add_argument("name")
    sp_mr.add_argument("--dry-run", action="store_true")
    sp_mp = mon_sub.add_parser("pause", help="Pause a monitor")
    sp_mp.add_argument("name")
    sp_mres = mon_sub.add_parser("resume", help="Resume a paused monitor")
    sp_mres.add_argument("name")
    sp_mm = mon_sub.add_parser("mode", help="Switch monitor mode (observe | active)")
    sp_mm.add_argument("name")
    sp_mm.add_argument("mode", choices=("observe", "active"))
    sp_mrst = mon_sub.add_parser("reset", help="Reset monitor cooldown & seen state")
    sp_mrst.add_argument("name")
    sp_mlog = mon_sub.add_parser("logs", help="Show recent monitor log lines")
    sp_mlog.add_argument("name")
    sp_mlog.add_argument("--lines", type=int, default=40)
    sp_matt = mon_sub.add_parser("attach", help="Attach to a persistent monitor session")
    sp_matt.add_argument("name")
    sp_minst = mon_sub.add_parser(
        "install-timer", help="Install 1-min tick timer (systemd/launchd)"
    )
    sp_minst.add_argument("--no-enable", action="store_true")

    # transfer
    sp_tr = sub.add_parser("transfer", help="Transfer a task to/from a remote peer over SSH")
    sp_tr.add_argument("slug")
    sp_tr.add_argument("peer", nargs="?", default=None)
    sp_tr.add_argument("--from", dest="from_peer", default=None)
    sp_tr.add_argument("--as", dest="target_slug", default=None)
    sp_tr.add_argument("--branch", default=None)
    sp_tr.add_argument("--agent", default=None)
    sp_tr.add_argument("--handoff", action="store_true")
    sp_tr.add_argument("--force", action="store_true")
    sp_tr.add_argument("--keep-source", action="store_true")
    sp_tr.add_argument("--purge-source", action="store_true")
    sp_tr.add_argument("--no-start", action="store_true")
    sp_tr.add_argument("--attach", action="store_true")

    # internal transfer RPCs
    sub.add_parser("_transfer-list")
    sp_ti = sub.add_parser("_transfer-inspect")
    sp_ti.add_argument("slug")
    sp_tp = sub.add_parser("_transfer-preflight")
    sp_tp.add_argument("--slug", required=True)
    sp_tp.add_argument("--repo", required=True)
    sp_tp.add_argument("--branch", default="")
    sp_tp.add_argument("--agent", required=True)
    sp_tp.add_argument("--force", action="store_true")
    sp_te = sub.add_parser("_transfer-export")
    sp_te.add_argument("slug")
    sp_te.add_argument("--transfer-id", default="")
    sp_te.add_argument("--stage-refs", action="store_true")
    sp_te.add_argument("--force", action="store_true")
    sp_te.add_argument("--handoff", action="store_true")
    sp_te.add_argument("--agent", default=None)
    sp_tim = sub.add_parser("_transfer-import")
    sp_tim.add_argument("--bundle", default="")
    sp_tim.add_argument("--peer-name", default="")
    sp_tim.add_argument("--direction", default="push")
    sp_tim.add_argument("--slug", default=None)
    sp_tim.add_argument("--branch", default=None)
    sp_tim.add_argument("--agent", default=None)
    sp_tim.add_argument("--handoff", action="store_true")
    sp_tim.add_argument("--force", action="store_true")
    sp_tim.add_argument("--no-start", action="store_true")
    sp_tf = sub.add_parser("_transfer-finalize")
    sp_tf.add_argument("slug")
    sp_tf.add_argument("--to", default="remote")
    sp_tf.add_argument("--transfer-id", default="")
    sp_tf.add_argument("--keep-source", action="store_true")
    sp_tf.add_argument("--purge-source", action="store_true")
    sp_tf.add_argument("--cleanup-only", action="store_true")

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(_normalize_argv(raw_argv))

    if args.command == "init":
        return _cmd_init(args)
    if args.command in ("context", "ctx"):
        return _cmd_context(args)

    try:
        config = load_config(args.config, context=args.context)
    except (FileNotFoundError, ContextError, ValueError) as exc:
        console.print(f"[red]{exc}[/]")
        return 1

    dispatch: dict[str, Any] = {
        "spawn": _cmd_spawn,
        "inbox": _cmd_inbox,
        "ls": _cmd_inbox,
        "attach": _cmd_attach,
        "rm": _cmd_rm,
        "archive": _cmd_archive,
        "resume": _cmd_resume,
        "notify": _cmd_notify,
        "action": _cmd_action,
        "tui": _cmd_tui,
        "mobile": _cmd_mobile,
        "preview": _cmd_preview,
        "paste": _cmd_paste,
        "lease": _cmd_lease,
        "run": _cmd_run,
        "repo": _cmd_repo,
        "stats": _cmd_stats,
        "reap": _cmd_reap,
        "tick": _cmd_tick,
        "monitors": _cmd_monitors,
        "transfer": _cmd_transfer,
    }
    if args.command.startswith("_transfer-"):
        return _cmd_internal_transfer(config, args)
    handler = dispatch.get(args.command)
    if handler is None:
        parser.print_help()
        return 1
    return int(handler(config, args))


if __name__ == "__main__":
    raise SystemExit(main())
