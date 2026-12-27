"""Notification hooks, machine RAM/disk stats, hardened prompt input, and Rich TUI."""

from __future__ import annotations

import asyncio
import base64
import binascii
import os
import re
import secrets
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty
from collections.abc import Callable, Generator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from prompt_toolkit import PromptSession
from prompt_toolkit.input.ansi_escape_sequences import ANSI_SEQUENCES
from prompt_toolkit.input.vt100_parser import _IS_PREFIX_OF_LONGER_MATCH_CACHE, Vt100Parser
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from rich.console import Console, Group
from rich.live import Live
from rich.markup import escape as rich_escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from orchard.agents import (
    AgentError,
    attach_tmux,
    set_terminal_title,
    spawn_agent_tmux,
    supported_agents,
    tmux_session_exists,
)
from orchard.broker import Lease, PoolBroker
from orchard.config import (
    MonitorConfig,
    OrchardConfig,
    create_and_register_repo,
    default_projects_dir,
    load_config,
)
from orchard.hooks import run_hook
from orchard.lifecycle import (
    archive_task,
    purge_active_task,
    purge_archived_task,
    resume_archived_task,
    revive_dead_task,
)
from orchard.monitors import (
    MON_STATUS_ALERT,
    MON_STATUS_ERROR,
    MON_STATUS_IDLE,
    MON_STATUS_OK,
    MON_STATUS_PAUSED,
    MON_STATUS_RUNNING,
    MON_STATUS_SPAWNED,
    MON_STATUS_WOKEN,
    MonitorState,
    MonitorStore,
    run_monitor_once,
    set_monitor_mode,
    sync_persistent_monitors,
)
from orchard.reaper import poll_agent_activity, reap_all
from orchard.tasks import (
    STATUS_BLOCKED,
    STATUS_DONE,
    STATUS_MONITORING,
    STATUS_NEEDS_INPUT,
    STATUS_READY_FOR_REVIEW,
    STATUS_READY_FOR_VISUAL,
    STATUS_RUNNING,
    STATUS_STOPPED,
    TaskRecord,
    TaskStore,
    filter_tasks,
    sanitize_slug,
)
from orchard.worktree import WorktreeError, create_ephemeral_worktree, is_first_time_slot

STATUS_STYLE = {
    STATUS_NEEDS_INPUT: "bold red",
    STATUS_BLOCKED: "bold magenta",
    STATUS_READY_FOR_VISUAL: "bold yellow",
    STATUS_READY_FOR_REVIEW: "bold green",
    STATUS_RUNNING: "cyan",
    STATUS_MONITORING: "blue",
    STATUS_DONE: "dim green",
    STATUS_STOPPED: "dim",
}

MONITOR_STATUS_STYLE = {
    MON_STATUS_OK: "green",
    MON_STATUS_IDLE: "dim",
    MON_STATUS_RUNNING: "cyan",
    MON_STATUS_ALERT: "bold yellow",
    MON_STATUS_SPAWNED: "bold cyan",
    MON_STATUS_WOKEN: "bold blue",
    MON_STATUS_ERROR: "bold red",
    MON_STATUS_PAUSED: "dim magenta",
}


def send_desktop_notification(
    title: str,
    body: str,
    *,
    urgency: str = "normal",
) -> bool:
    """No-op default; configure `[hooks].on_notify` to plug in notifications or webhooks."""
    del title, body, urgency
    return False


def notify_for_status(
    task: TaskRecord,
    *,
    config: OrchardConfig | None = None,
    quiet: bool = False,
) -> bool:
    """Invoke the configured `on_notify` hook when a task status changes."""
    if quiet or config is None:
        return False
    results = run_hook(
        config,
        "on_notify",
        slug=task.slug,
        repo=task.repo,
        branch=task.branch,
        worktree=task.worktree,
        status=task.status,
        message=task.message,
    )
    return any(r.ok for r in results)


@dataclass
class HostMemory:
    host: str
    total_gib: float
    used_gib: float
    available_gib: float
    swap_used_gib: float = 0.0
    disk_total_gib: float = 0.0
    disk_avail_gib: float = 0.0
    error: str = ""


def read_linux_memory(disk_path: Path | None = None) -> HostMemory:
    try:
        info: dict[str, int] = {}
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                parts = rest.strip().split()
                if parts and parts[0].isdigit():
                    info[key] = int(parts[0])  # KiB
        total = info.get("MemTotal", 0) / (1024 * 1024)
        avail = info.get("MemAvailable", 0) / (1024 * 1024)
        swap_total = info.get("SwapTotal", 0) / (1024 * 1024)
        swap_free = info.get("SwapFree", 0) / (1024 * 1024)
        target_path = disk_path if (disk_path and disk_path.exists()) else Path.home()
        du = shutil.disk_usage(target_path)
        return HostMemory(
            host="local (linux)",
            total_gib=total,
            used_gib=max(0.0, total - avail),
            available_gib=avail,
            swap_used_gib=max(0.0, swap_total - swap_free),
            disk_total_gib=du.total / (1024**3),
            disk_avail_gib=du.free / (1024**3),
        )
    except OSError as exc:
        return HostMemory(
            host="local (linux)", total_gib=0, used_gib=0, available_gib=0, error=str(exc)
        )


def read_macos_memory(disk_path: Path | None = None) -> HostMemory:
    try:
        tot = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True).strip()) / (
            1024**3
        )
        vm = subprocess.check_output(["vm_stat"], text=True)
        ps_match = re.search(r"page size of (\d+)", vm)
        ps = int(ps_match.group(1)) if ps_match else 4096

        def _pages(key: str) -> int:
            m = re.search(rf"{re.escape(key)}:\s+(\d+)", vm)
            return int(m.group(1)) if m else 0

        free_pages = sum(
            _pages(k)
            for k in ("Pages free", "Pages inactive", "Pages speculative", "Pages purgeable")
        )
        avail = free_pages * ps / (1024**3)
        target_path = disk_path if (disk_path and disk_path.exists()) else Path.home()
        du = shutil.disk_usage(target_path)
        return HostMemory(
            host="local (macOS)",
            total_gib=tot,
            used_gib=max(0.0, tot - avail),
            available_gib=avail,
            disk_total_gib=du.total / (1024**3),
            disk_avail_gib=du.free / (1024**3),
        )
    except Exception as exc:
        return HostMemory(
            host="local (macOS)", total_gib=0, used_gib=0, available_gib=0, error=str(exc)
        )


def read_local_memory(disk_path: Path | None = None) -> HostMemory:
    if sys.platform == "darwin":
        return read_macos_memory(disk_path=disk_path)
    return read_linux_memory(disk_path=disk_path)


_REMOTE_MEM_PY = """
import os, re, subprocess, sys
if sys.platform == "darwin":
    tot = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"])) / (1024**3)
    vm = subprocess.check_output(["vm_stat"], text=True)
    m_ps = re.search(r"page size of (\\d+)", vm)
    ps = int(m_ps.group(1)) if m_ps else 4096
    g = lambda k: (m := re.search(k + r":\\s+(\\d+)", vm)) and int(m.group(1)) or 0
    free_keys = ("Pages free", "Pages inactive", "Pages speculative", "Pages purgeable")
    free_pages = sum(g(k) for k in free_keys)
    avail = free_pages * ps / (1024**3)
    swap = 0.0
else:
    info = {}
    with open("/proc/meminfo") as fh:
        for line in fh:
            k, _, r = line.partition(":")
            p = r.split()
            if p and p[0].isdigit():
                info[k] = int(p[0])
    tot = info.get("MemTotal", 0) / (1024 * 1024)
    avail = info.get("MemAvailable", 0) / (1024 * 1024)
    swap = max(0.0, (info.get("SwapTotal", 0) - info.get("SwapFree", 0)) / (1024 * 1024))
st = os.statvfs(os.path.expanduser("~"))
dtot = st.f_blocks * st.f_frsize / (1024**3)
davail = st.f_bavail * st.f_frsize / (1024**3)
print(f"{tot:.2f} {avail:.2f} {swap:.2f} {dtot:.2f} {davail:.2f}")
""".strip()


def read_remote_host_memory(ssh_host: str, *, timeout: int = 3) -> HostMemory:
    """Query RAM, swap, and home disk stats from a remote Linux or macOS host over SSH."""
    cmd = f"python3 -c {shlex.quote(_REMOTE_MEM_PY)}"
    try:
        proc = subprocess.run(
            ["ssh", "-o", f"ConnectTimeout={timeout}", "-o", "BatchMode=yes", ssh_host, cmd],
            text=True,
            capture_output=True,
            timeout=timeout + 2,
        )
        if proc.returncode != 0:
            return HostMemory(
                host=ssh_host,
                total_gib=0,
                used_gib=0,
                available_gib=0,
                error=proc.stderr.strip() or f"ssh exit {proc.returncode}",
            )
        tot_s, avail_s, swap_s, dtot_s, davail_s = proc.stdout.strip().split()
        tot = float(tot_s)
        avail = float(avail_s)
        return HostMemory(
            host=ssh_host,
            total_gib=tot,
            used_gib=max(0.0, tot - avail),
            available_gib=avail,
            swap_used_gib=float(swap_s),
            disk_total_gib=float(dtot_s),
            disk_avail_gib=float(davail_s),
        )
    except Exception as exc:
        return HostMemory(
            host=ssh_host,
            total_gib=0,
            used_gib=0,
            available_gib=0,
            error=str(exc),
        )


def read_remote_hosts_memory(config: OrchardConfig, *, timeout: int = 3) -> list[HostMemory]:
    return [
        read_remote_host_memory(ssh_host, timeout=timeout) for ssh_host in config.remote_hosts()
    ]


def _age(ts: float, now: float) -> str:
    delta = max(0, int(now - ts))
    if delta < 60:
        return f"{delta}s"
    if delta < 3600:
        return f"{delta // 60}m"
    return f"{delta // 3600}h{(delta % 3600) // 60:02d}m"


def _list_live_tmux_sessions() -> set[str]:
    proc = subprocess.run(
        ["tmux", "list-sessions", "-F", "#{session_name}"],
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        return set()
    return {line.strip() for line in proc.stdout.splitlines() if line.strip()}


def _clamp_scroll(selected_idx: int, scroll_offset: int, total: int, max_rows: int) -> int:
    """Keep selected_idx visible inside [scroll_offset, scroll_offset + max_rows)."""
    if total <= max_rows or max_rows <= 0:
        return 0
    if selected_idx < scroll_offset:
        scroll_offset = selected_idx
    elif selected_idx >= scroll_offset + max_rows:
        scroll_offset = selected_idx - max_rows + 1
    return max(0, min(scroll_offset, total - max_rows))


def _scroll_suffix(start: int, end: int, total: int) -> str:
    if total <= (end - start):
        return ""
    up = "↑ " if start > 0 else ""
    down = " ↓" if end < total else ""
    return f" ({up}{start + 1}–{end} of {total}{down})"


def build_tasks_table(
    tasks: list[TaskRecord],
    now: float,
    *,
    selected_idx: int | None = None,
    live_sessions: set[str] | None = None,
    scroll_offset: int = 0,
    max_rows: int | None = None,
) -> Table:
    total = len(tasks)
    if max_rows is not None and total > max_rows:
        start = max(0, min(scroll_offset, total - max_rows))
        end = min(total, start + max_rows)
        visible = tasks[start:end]
        title = f"Agent Inbox{_scroll_suffix(start, end, total)}"
    else:
        start = 0
        visible = tasks
        title = "Agent Inbox"

    table = Table(title=title, expand=True)
    table.add_column("Task", style="bold", no_wrap=True, min_width=22, max_width=28)
    table.add_column("Repo", min_width=7, max_width=9, no_wrap=True)
    table.add_column("Agent", min_width=6, max_width=7, no_wrap=True)
    table.add_column("Status", min_width=17, max_width=18, no_wrap=True)
    table.add_column("tmux", min_width=4, max_width=6, no_wrap=True)
    table.add_column("Age", min_width=6, max_width=7, justify="right", no_wrap=True)
    table.add_column("Message / Prompt", ratio=1, no_wrap=True, overflow="ellipsis")

    if not visible:
        table.add_row(
            "[dim](no active tasks)[/dim]",
            "",
            "",
            "",
            "",
            "",
            'Press "n" to spawn or run: orchard spawn <slug> "..."',
        )
        return table

    sessions = _list_live_tmux_sessions() if live_sessions is None else live_sessions
    for offset_idx, t in enumerate(visible):
        idx = start + offset_idx
        is_selected = selected_idx is not None and idx == selected_idx
        style = STATUS_STYLE.get(t.status, "")
        alive = "up" if t.tmux_session in sessions else "[dim]dead[/dim]"
        summary = (t.message or t.prompt).replace("\n", " ").strip()
        label = f"▸ {t.slug}" if is_selected else f"  {t.slug}"
        row_style = "reverse" if is_selected else ""
        table.add_row(
            label,
            t.repo,
            t.agent,
            Text(t.status, style=style),
            alive,
            _age(t.updated_at, now),
            summary,
            style=row_style,
        )
    return table


def build_archive_table(
    archived: list[TaskRecord],
    now: float,
    *,
    selected_idx: int | None = None,
    query: str = "",
    total_count: int | None = None,
    scroll_offset: int = 0,
    max_rows: int | None = None,
) -> Table:
    filtered_total = len(archived)
    if max_rows is not None and filtered_total > max_rows:
        start = max(0, min(scroll_offset, filtered_total - max_rows))
        end = min(filtered_total, start + max_rows)
        visible = archived[start:end]
        scroll_info = _scroll_suffix(start, end, filtered_total)
    else:
        start = 0
        visible = archived
        scroll_info = ""

    if query:
        total = filtered_total if total_count is None else total_count
        title = f'Archived Tasks — search: "{query}" ({filtered_total}/{total}){scroll_info}'
    else:
        title = f"Archived Tasks (resumable){scroll_info}"
    table = Table(title=title, expand=True)
    table.add_column("Task", style="bold", no_wrap=True, min_width=22, max_width=28)
    table.add_column("Repo", min_width=7, max_width=9, no_wrap=True)
    table.add_column("Agent", min_width=6, max_width=7, no_wrap=True)
    table.add_column("Branch", min_width=16, max_width=32, no_wrap=True, overflow="ellipsis")
    table.add_column("Archived", min_width=8, max_width=9, justify="right", no_wrap=True)
    table.add_column("Last Summary / Prompt", ratio=1, no_wrap=True, overflow="ellipsis")

    if not visible:
        empty_msg = (
            f'No archived tasks match "{query}". Press Esc to clear search.'
            if query
            else 'Press "a" or Esc to return to Agent Inbox'
        )
        table.add_row("[dim](no archived tasks)[/dim]", "", "", "", "", empty_msg)
        return table

    for offset_idx, t in enumerate(visible):
        idx = start + offset_idx
        is_selected = selected_idx is not None and idx == selected_idx
        label = f"▸ {t.slug}" if is_selected else f"  {t.slug}"
        row_style = "reverse" if is_selected else ""
        summary = (t.message or t.prompt).replace("\n", " ").strip()
        table.add_row(
            label,
            t.repo,
            t.agent,
            t.branch,
            _age(t.archived_at or t.updated_at, now),
            summary,
            style=row_style,
        )
    return table


def _future_delta(ts: float, now: float) -> str:
    if ts <= 0:
        return "due"
    delta = int(ts - now)
    if delta <= 0:
        return "due"
    if delta < 60:
        return f"in {delta}s"
    if delta < 3600:
        return f"in {delta // 60}m"
    if delta < 86400:
        return f"in {delta // 3600}h{(delta % 3600) // 60:02d}m"
    return f"in {delta // 86400}d{(delta % 86400) // 3600}h"


def build_monitors_table(
    items: list[tuple[MonitorConfig, MonitorState]],
    now: float,
    *,
    selected_idx: int | None = None,
    live_sessions: set[str] | None = None,
) -> Table:
    table = Table(title="Periodic Monitors", expand=True)
    table.add_column("Monitor", style="bold", no_wrap=True, min_width=16, max_width=24)
    table.add_column("Every", min_width=5, max_width=6, no_wrap=True)
    table.add_column("Mode", min_width=7, max_width=8, no_wrap=True)
    table.add_column("State", min_width=9, max_width=10, no_wrap=True)
    table.add_column("Last", min_width=6, max_width=7, justify="right", no_wrap=True)
    table.add_column("Next", min_width=7, max_width=9, justify="right", no_wrap=True)
    table.add_column(
        "Active / Session", min_width=16, max_width=26, no_wrap=True, overflow="ellipsis"
    )
    table.add_column("Summary / Last Outcome", ratio=1, no_wrap=True, overflow="ellipsis")

    if not items:
        table.add_row(
            "[dim](no monitors configured)[/dim]",
            "",
            "",
            "",
            "",
            "",
            "",
            "Add [monitors.<name>] entries to config.toml",
        )
        return table

    sessions = _list_live_tmux_sessions() if live_sessions is None else live_sessions
    for idx, (mon, st) in enumerate(items):
        is_selected = selected_idx is not None and idx == selected_idx
        label = f"▸ {mon.name}" if is_selected else f"  {mon.name}"
        row_style = "reverse" if is_selected else ""
        eff_mode = st.effective_mode(mon)
        mode_style = "bold green" if eff_mode == "active" else "dim yellow"
        state_val = MON_STATUS_PAUSED if st.paused else st.status
        state_style = MONITOR_STATUS_STYLE.get(state_val, "")
        last_str = _age(st.last_run_at, now) if st.last_run_at > 0 else "never"
        next_str = "paused" if st.paused else _future_delta(st.next_run_at, now)

        if st.active_task_slug:
            linked = st.active_task_slug
        elif st.persistent_session:
            up = "up" if st.persistent_session in sessions else "down"
            linked = f"{st.persistent_session} ({up})"
        else:
            linked = "—"

        summary = st.last_summary or st.last_outcome or "[dim](not run yet)[/dim]"
        if st.last_outcome and st.last_outcome not in summary:
            summary = f"{summary} | last: {st.last_outcome}"
        summary = summary.replace("\n", " ").strip()

        table.add_row(
            label,
            mon.schedule,
            Text(eff_mode, style=mode_style),
            Text(state_val, style=state_style),
            last_str,
            next_str,
            linked,
            summary,
            style=row_style,
        )
    return table


def build_monitors_strip(items: list[tuple[MonitorConfig, MonitorState]]) -> Text | None:
    if not items:
        return None
    parts: list[tuple[str, str]] = [("Monitors: ", "bold")]
    for idx, (mon, st) in enumerate(items):
        if idx > 0:
            parts.append((" · ", "dim"))
        state_val = MON_STATUS_PAUSED if st.paused else st.status
        style = MONITOR_STATUS_STYLE.get(state_val, "dim")
        mode_tag = "" if st.effective_mode(mon) == "active" else " (obs)"
        parts.append((f"{mon.name}:{state_val}{mode_tag}", style))
    parts.append(("  [m: view]", "dim"))
    return Text.assemble(*parts)


def build_pools_table(status: dict[str, Any]) -> Table:
    now = float(status["now"])
    slots: dict[str, Lease | None] = status["slots"]
    pools: dict[str, list[str]] = status["pools"]
    waiters = status["waiters"]

    table = Table(title="Resource Pools", expand=True)
    table.add_column("Slot", style="bold")
    table.add_column("Pools")
    table.add_column("State", width=10)
    table.add_column("Holder")
    table.add_column("TTL left", width=9, justify="right")

    slot_to_pools: dict[str, list[str]] = {}
    for pool_name, pool_slots in pools.items():
        for s in pool_slots:
            slot_to_pools.setdefault(s, []).append(pool_name)

    for slot, lease in slots.items():
        pool_label = ", ".join(slot_to_pools.get(slot, []))
        if lease is None:
            table.add_row(slot, pool_label, "[green]free[/green]", "", "")
        else:
            left = max(0, int(lease.expires_at - now))
            left_s = f"{left // 60}m{left % 60:02d}s"
            table.add_row(
                slot,
                pool_label,
                f"[yellow]{lease.pool}[/yellow]",
                f"{lease.holder} ({lease.priority})",
                left_s,
            )

    if waiters:
        table.add_section()
        for idx, w in enumerate(waiters, 1):
            table.add_row(
                f"queue #{idx}",
                w.pool,
                f"[magenta]{w.priority}[/magenta]",
                w.holder,
                _age(w.created_at, now),
            )
    return table


def _format_disk(avail_gib: float, total_gib: float, *, warn_gib: float, crit_gib: float) -> str:
    if total_gib <= 0:
        return ""
    if avail_gib < crit_gib:
        color = "bold red"
        tag = " LOW DISK!"
    elif avail_gib < warn_gib:
        color = "bold yellow"
        tag = " low"
    else:
        color = "green"
        tag = ""
    return f"  •  Disk: [{color}]{avail_gib:.0f} GiB free{tag}[/{color}] / {total_gib:.0f} GiB"


def build_memory_panel(
    local_mem: HostMemory,
    remote_mems: list[HostMemory] | None = None,
    *,
    extra: list[HostMemory] | None = None,
) -> Panel:
    lines: list[str] = []
    hosts = [local_mem, *(remote_mems or []), *(extra or [])]
    for m in hosts:
        if m.error:
            lines.append(f"[bold]{m.host}:[/bold] [red]{m.error}[/red]")
        else:
            swap_part = f"  swap: {m.swap_used_gib:.1f} GiB" if m.swap_used_gib > 0.05 else ""
            disk_part = _format_disk(
                m.disk_avail_gib,
                m.disk_total_gib,
                warn_gib=50.0,
                crit_gib=20.0,
            )
            lines.append(
                f"[bold]{m.host}:[/bold] RAM {m.used_gib:.1f}/{m.total_gib:.1f} GiB "
                f"([green]{m.available_gib:.1f} GiB avail[/green]){swap_part}{disk_part}"
            )
    return Panel("\n".join(lines), title="Machine Resources (RAM & Disk)", expand=True)


def _read_key(timeout: float) -> str | None:
    """Read a single keypress (including arrow keys) from stdin with timeout."""
    fd = sys.stdin.fileno()
    ready, _, _ = select.select([fd], [], [], timeout)
    if not ready:
        return None
    ch = os.read(fd, 1)
    if not ch:
        return None
    if ch == b"\x1b":
        # Wait up to 50ms for escape-sequence bytes so split SSH packets aren't
        # misread as bare ESC + stray characters.
        seq = b""
        deadline = time.monotonic() + 0.05
        while len(seq) < 3:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            r2, _, _ = select.select([fd], [], [], remaining)
            if not r2:
                break
            chunk = os.read(fd, 3 - len(seq))
            if not chunk:
                break
            seq += chunk
            if seq.startswith((b"[A", b"[B", b"[5~", b"[6~")):
                break
        if seq:
            if seq.startswith(b"[A"):
                return "UP"
            if seq.startswith(b"[B"):
                return "DOWN"
            if seq.startswith(b"[5~"):
                return "PGUP"
            if seq.startswith(b"[6~"):
                return "PGDN"
        return "ESC"
    if ch in (b"\r", b"\n"):
        return "ENTER"
    if ch in (b"\x7f", b"\x08"):
        return "BACKSPACE"
    if ch == b"\x03":
        return "CTRL_C"
    return ch.decode("utf-8", errors="ignore")


_MAX_CLIPBOARD_BYTES = 25 * 1024 * 1024
_OSC5522_PREFIX = b"\x1b]5522;"
_FALLBACK_CLIPBOARD_TOKEN: str | None = None


@dataclass
class ClipboardContent:
    image_bytes: bytes | None = None
    image_ext: str = ""
    text: str = ""


def _is_ssh_session() -> bool:
    return bool(os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"))


def _is_osc5522_terminal() -> bool:
    """Return True when directly attached to a Kitty/Ghostty TTY supporting OSC 5522.

    tmux does not forward incoming OSC 5522 responses back to inner panes, so we skip
    OSC 5522 whenever running inside tmux and rely on fallback backends instead.
    """
    if os.environ.get("TMUX"):
        return False
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    if os.environ.get("KITTY_WINDOW_ID"):
        return True
    term = os.environ.get("TERM", "").lower()
    if "kitty" in term or "ghostty" in term:
        return True
    term_program = os.environ.get("TERM_PROGRAM", "").lower()
    return term_program in ("kitty", "ghostty")


def _load_or_create_clipboard_token(state_dir: Path | None) -> str:
    """Return a stable per-context token so Kitty's 'Always allow' persists across runs."""
    global _FALLBACK_CLIPBOARD_TOKEN
    if state_dir is not None:
        token_path = state_dir / "clipboard-token"
        try:
            if token_path.exists():
                existing = token_path.read_text(encoding="utf-8").strip()
                if existing:
                    return existing
            state_dir.mkdir(parents=True, exist_ok=True)
            token = secrets.token_urlsafe(24)
            try:
                fd = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                existing = token_path.read_text(encoding="utf-8").strip()
                if existing:
                    return existing
                tmp_fd, tmp_name = tempfile.mkstemp(prefix=".clipboard-token-", dir=state_dir)
                try:
                    os.fchmod(tmp_fd, 0o600)
                    with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
                        handle.write(token + "\n")
                    os.replace(tmp_name, token_path)
                except BaseException:
                    Path(tmp_name).unlink(missing_ok=True)
                    raise
                return token
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(token + "\n")
            except BaseException:
                token_path.unlink(missing_ok=True)
                raise
            return token
        except OSError:
            pass
    if _FALLBACK_CLIPBOARD_TOKEN is None:
        _FALLBACK_CLIPBOARD_TOKEN = secrets.token_urlsafe(24)
    return _FALLBACK_CLIPBOARD_TOKEN


def _build_osc5522_read_sequence(
    mimes: list[str],
    *,
    token: str,
    app_name: str = "orchard",
) -> bytes:
    name_b64 = base64.b64encode(app_name.encode("utf-8")).decode("ascii")
    pw_b64 = base64.b64encode(token.encode("utf-8")).decode("ascii")
    payload_b64 = base64.b64encode(" ".join(mimes).encode("ascii")).decode("ascii")
    return f"\x1b]5522;type=read:name={name_b64}:pw={pw_b64};{payload_b64}\x1b\\".encode("ascii")


def _parse_osc5522_packets(
    buf: bytes,
) -> tuple[list[tuple[dict[str, str], str]], bytes, bytes]:
    """Extract complete OSC 5522 packets from `buf`.

    Returns `(packets, remainder, stray)` where `stray` preserves any non-OSC5522 input
    bytes (e.g. user typing during transfer) and `remainder` holds any trailing partial
    OSC 5522 packet or prefix.
    """
    packets: list[tuple[dict[str, str], str]] = []
    stray = bytearray()
    pos = 0
    while True:
        start = buf.find(_OSC5522_PREFIX, pos)
        if start == -1:
            tail = buf[pos:]
            # Preserve a trailing partial prefix (e.g. b"\x1b]55") across read boundaries.
            keep = 0
            for n in range(min(len(tail), len(_OSC5522_PREFIX) - 1), 0, -1):
                if _OSC5522_PREFIX.startswith(tail[-n:]):
                    keep = n
                    break
            if keep:
                stray.extend(tail[:-keep])
                return packets, tail[-keep:], bytes(stray)
            stray.extend(tail)
            return packets, b"", bytes(stray)
        if start > pos:
            stray.extend(buf[pos:start])
        body_start = start + len(_OSC5522_PREFIX)
        st_idx = buf.find(b"\x1b\\", body_start)
        bel_idx = buf.find(b"\x07", body_start)
        candidates = [idx for idx in (st_idx, bel_idx) if idx != -1]
        if not candidates:
            return packets, buf[start:], bytes(stray)
        end = min(candidates)
        term_len = 2 if end == st_idx else 1
        body = buf[body_start:end].decode("ascii", errors="ignore")
        meta_str, _, payload_str = body.partition(";")
        meta: dict[str, str] = {}
        for part in meta_str.split(":"):
            if "=" in part:
                k, v = part.split("=", 1)
                meta[k] = v
        packets.append((meta, payload_str))
        pos = end + term_len


def _read_clipboard_osc5522(
    *,
    want_image: bool,
    token: str,
    app_name: str = "orchard",
    initial_timeout: float = 10.0,
    chunk_timeout: float = 2.0,
    max_bytes: int = _MAX_CLIPBOARD_BYTES,
    on_unconsumed: Callable[[bytes], None] | None = None,
) -> ClipboardContent | None:
    """Read image/text from the user's local terminal clipboard via Kitty OSC 5522."""
    mimes = ["image/png", "image/jpeg", "text/plain"] if want_image else ["text/plain"]
    seq = _build_osc5522_read_sequence(mimes, token=token, app_name=app_name)
    fd_in = sys.stdin.fileno()
    fd_out = sys.stdout.fileno()
    try:
        sys.stdout.flush()
        os.write(fd_out, seq)
    except OSError:
        return None

    chunks: dict[str, bytearray] = {}
    stray_buf = bytearray()
    total_bytes = 0
    oversized = False
    current_mime = ""
    got_ok = False
    done = False
    rejected = False
    buf = b""
    deadline = time.monotonic() + initial_timeout

    while not done and not rejected:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            ready, _, _ = select.select([fd_in], [], [], remaining)
        except (OSError, ValueError):
            break
        if not ready:
            break
        try:
            data = os.read(fd_in, 65536)
        except BlockingIOError:
            continue
        except OSError:
            break
        if not data:
            break
        # Disambiguate a bare Escape keypress from the start of an OSC 5522 reply.
        if not got_ok and not buf and data == b"\x1b":
            try:
                more_ready, _, _ = select.select([fd_in], [], [], 0.05)
            except (OSError, ValueError):
                more_ready = []
            if more_ready:
                try:
                    extra = os.read(fd_in, 65536)
                    if extra:
                        data += extra
                except (BlockingIOError, OSError):
                    pass
            if data == b"\x1b":
                stray_buf.extend(data)
                break
        # Let the user cancel cleanly with Ctrl-C or Escape while a dialog is open.
        if (
            not got_ok
            and _OSC5522_PREFIX not in data
            and any(tok in data for tok in (b"\x03", b"\x1b[99;5u", b"\x1b[27u"))
        ):
            stray_buf.extend(data)
            break
        buf += data
        packets, buf, stray = _parse_osc5522_packets(buf)
        if stray:
            stray_buf.extend(stray)
        for meta, payload in packets:
            if meta.get("type") not in (None, "read"):
                continue
            status = meta.get("status", "")
            if status == "OK":
                got_ok = True
                deadline = time.monotonic() + chunk_timeout
            elif status == "DATA":
                got_ok = True
                deadline = time.monotonic() + chunk_timeout
                if "mime" in meta:
                    try:
                        decoded_mime = base64.b64decode(meta["mime"]).decode(
                            "utf-8", errors="ignore"
                        )
                    except (binascii.Error, ValueError):
                        decoded_mime = ""
                    current_mime = decoded_mime.split(";")[0].strip().lower()
                if current_mime and payload and not oversized:
                    try:
                        raw = base64.b64decode(payload)
                    except (binascii.Error, ValueError):
                        raw = b""
                    if raw:
                        if total_bytes + len(raw) > max_bytes:
                            oversized = True
                            chunks.clear()
                        else:
                            chunks.setdefault(current_mime, bytearray()).extend(raw)
                            total_bytes += len(raw)
            elif status == "DONE":
                done = True
                break
            elif status:
                # Terminal rejected or does not support the read (e.g. EPERM, ENOSYS, EBUSY).
                rejected = True
                break

    if buf and not buf.startswith(_OSC5522_PREFIX):
        stray_buf.extend(buf)
    if stray_buf and on_unconsumed is not None:
        on_unconsumed(bytes(stray_buf))

    if not done or rejected or oversized:
        return None

    if want_image:
        if chunks.get("image/png"):
            return ClipboardContent(image_bytes=bytes(chunks["image/png"]), image_ext="png")
        if chunks.get("image/jpeg"):
            return ClipboardContent(image_bytes=bytes(chunks["image/jpeg"]), image_ext="jpg")
    if chunks.get("text/plain"):
        return ClipboardContent(text=bytes(chunks["text/plain"]).decode("utf-8", errors="replace"))
    return None


def _remote_clipboard_display_env_snippet(display_override: str = "") -> str:
    """Return a bash snippet that discovers/exports the active remote Linux GUI session."""
    override = display_override.strip()
    override_stmt = ""
    if override:
        if override.startswith("wayland-"):
            override_stmt = f"export WAYLAND_DISPLAY={shlex.quote(override)}; "
        else:
            override_stmt = f"export DISPLAY={shlex.quote(override)}; "
    return (
        'export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"; '
        'export DBUS_SESSION_BUS_ADDRESS='
        '"${DBUS_SESSION_BUS_ADDRESS:-unix:path=$XDG_RUNTIME_DIR/bus}"; '
        f"{override_stmt}"
        "if command -v systemctl >/dev/null 2>&1; then "
        "while IFS='=' read -r _k _v; do "
        'case "$_k" in '
        'DISPLAY) [ -z "${DISPLAY:-}" ] && [ -n "$_v" ] && export DISPLAY="$_v" ;; '
        'XAUTHORITY) [ -z "${XAUTHORITY:-}" ] && [ -n "$_v" ] && export XAUTHORITY="$_v" ;; '
        'WAYLAND_DISPLAY) [ -z "${WAYLAND_DISPLAY:-}" ] && [ -n "$_v" ] '
        '&& export WAYLAND_DISPLAY="$_v" ;; '
        'XDG_SESSION_TYPE) [ -z "${XDG_SESSION_TYPE:-}" ] && [ -n "$_v" ] '
        '&& export XDG_SESSION_TYPE="$_v" ;; '
        "esac; "
        "done < <(systemctl --user show-environment 2>/dev/null || true); "
        "fi; "
        'if [ -z "${WAYLAND_DISPLAY:-}" ] && [ -d "$XDG_RUNTIME_DIR" ]; then '
        'for _sock in "$XDG_RUNTIME_DIR"/wayland-*; do '
        '[ -S "$_sock" ] && export WAYLAND_DISPLAY="$(basename "$_sock")" && break; '
        "done; "
        "fi; "
        'if [ -z "${DISPLAY:-}" ] && [ -d /tmp/.X11-unix ]; then '
        "for _sock in /tmp/.X11-unix/X*; do "
        'if [ -S "$_sock" ] && [ -O "$_sock" ]; then '
        'export DISPLAY=":${_sock##*/X}"; break; '
        "fi; "
        "done; "
        "fi; "
        'if [ -z "${XAUTHORITY:-}" ]; then '
        'if [ -f "$XDG_RUNTIME_DIR/gdm/Xauthority" ]; then '
        'export XAUTHORITY="$XDG_RUNTIME_DIR/gdm/Xauthority"; '
        'elif [ -f "$HOME/.Xauthority" ]; then '
        'export XAUTHORITY="$HOME/.Xauthority"; '
        "fi; "
        "fi; "
        'export DISPLAY="${DISPLAY:-:0}"; '
    )


def _read_clipboard_remote_linux(
    config: OrchardConfig,
    *,
    want_image: bool,
) -> ClipboardContent | None:
    """Fallback: read clipboard image/text from configured remote Linux desktop over SSH."""
    remote_host = config.clipboard.effective_remote_ssh_host
    if not remote_host:
        return None
    display_snippet = _remote_clipboard_display_env_snippet(config.clipboard.display)
    want_img_flag = "1" if want_image else "0"
    remote_script = (
        f"{display_snippet}"
        f"_want_img={want_img_flag}; "
        'if [ "$_want_img" = "1" ]; then '
        'if [ -n "${WAYLAND_DISPLAY:-}" ] && command -v wl-paste >/dev/null 2>&1; then '
        '_types="$(wl-paste --list-types 2>/dev/null || true)"; '
        'if printf "%s\\n" "$_types" | grep -qx "image/png"; then '
        'printf "MIME:image/png\\n"; wl-paste --type image/png; exit 0; '
        'elif printf "%s\\n" "$_types" | grep -qx "image/jpeg"; then '
        'printf "MIME:image/jpeg\\n"; wl-paste --type image/jpeg; exit 0; '
        "fi; "
        "fi; "
        'if [ -n "${DISPLAY:-}" ] && command -v xclip >/dev/null 2>&1; then '
        '_targets="$(xclip -selection clipboard -t TARGETS -o 2>/dev/null || true)"; '
        'if printf "%s\\n" "$_targets" | grep -qx "image/png"; then '
        'printf "MIME:image/png\\n"; xclip -selection clipboard -t image/png -o; exit 0; '
        'elif printf "%s\\n" "$_targets" | grep -qx "image/jpeg"; then '
        'printf "MIME:image/jpeg\\n"; xclip -selection clipboard -t image/jpeg -o; exit 0; '
        "fi; "
        "fi; "
        "fi; "
        'if [ -n "${WAYLAND_DISPLAY:-}" ] && command -v wl-paste >/dev/null 2>&1; then '
        '_txt="$(wl-paste --no-newline 2>/dev/null || true)"; '
        'if [ -n "$_txt" ]; then printf "MIME:text/plain\\n%s" "$_txt"; exit 0; fi; '
        "fi; "
        'if [ -n "${DISPLAY:-}" ] && command -v xclip >/dev/null 2>&1; then '
        'printf "MIME:text/plain\\n"; xclip -selection clipboard -o 2>/dev/null; exit 0; '
        "fi; "
        "exit 1"
    )
    try:
        proc = subprocess.run(
            [
                "ssh",
                "-T",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=3",
                remote_host,
                f"bash -lc {shlex.quote(remote_script)}",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=6,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    header_bytes, sep, body = proc.stdout.partition(b"\n")
    if not sep:
        return None
    header = header_bytes.decode("ascii", errors="ignore").strip()
    if header == "MIME:image/png" and body:
        return ClipboardContent(image_bytes=body, image_ext="png")
    if header == "MIME:image/jpeg" and body:
        return ClipboardContent(image_bytes=body, image_ext="jpg")
    if header == "MIME:text/plain" and body:
        return ClipboardContent(text=body.decode("utf-8", errors="replace"))
    return None


def _write_attachment_bytes(
    data: bytes,
    ext: str,
    attachments_dir: Path,
    prefix: str,
) -> Path:
    attachments_dir.mkdir(parents=True, exist_ok=True)
    ts = int(time.time() * 1000)
    out_path = attachments_dir / f"{prefix}-{ts}.{ext}"
    out_path.write_bytes(data)
    return out_path


def _save_macos_clipboard_image(attachments_dir: Path, prefix: str) -> Path | None:
    """Save PNG image from local macOS clipboard via pngpaste or osascript."""
    if shutil.which("pngpaste"):
        proc = subprocess.run(["pngpaste", "-"], capture_output=True)
        if proc.returncode == 0 and proc.stdout:
            return _write_attachment_bytes(proc.stdout, "png", attachments_dir, prefix)
    if shutil.which("osascript"):
        tmp_fd, tmp_name = tempfile.mkstemp(prefix="orchard-clip-", suffix=".png")
        os.close(tmp_fd)
        tmp_path = Path(tmp_name)
        try:
            script = (
                f'set outFile to open for access POSIX file "{tmp_path}" with write permission\n'
                "try\n"
                "  write (the clipboard as «class PNGf») to outFile\n"
                "  close access outFile\n"
                "on error errMsg\n"
                "  close access outFile\n"
                "  error errMsg\n"
                "end try\n"
            )
            proc = subprocess.run(["osascript", "-e", script], capture_output=True)
            if proc.returncode == 0 and tmp_path.exists():
                data = tmp_path.read_bytes()
                if data:
                    return _write_attachment_bytes(data, "png", attachments_dir, prefix)
        finally:
            tmp_path.unlink(missing_ok=True)
    return None


def _save_clipboard_image(attachments_dir: Path, prefix: str) -> Path | None:
    """If the local clipboard holds a PNG/JPEG image, save it and return its path."""
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-paste"):
        types_proc = subprocess.run(
            ["wl-paste", "--list-types"],
            text=True,
            capture_output=True,
        )
        if types_proc.returncode == 0:
            types = {line.strip() for line in types_proc.stdout.splitlines() if line.strip()}
            wl_mime_ext: tuple[str, str] | None = None
            if "image/png" in types:
                wl_mime_ext = ("image/png", "png")
            elif "image/jpeg" in types:
                wl_mime_ext = ("image/jpeg", "jpg")
            if wl_mime_ext is not None:
                img_proc = subprocess.run(
                    ["wl-paste", "--type", wl_mime_ext[0]],
                    capture_output=True,
                )
                if img_proc.returncode == 0 and img_proc.stdout:
                    return _write_attachment_bytes(
                        img_proc.stdout, wl_mime_ext[1], attachments_dir, prefix
                    )

    if shutil.which("xclip"):
        targets_proc = subprocess.run(
            ["xclip", "-selection", "clipboard", "-t", "TARGETS", "-o"],
            text=True,
            capture_output=True,
        )
        if targets_proc.returncode == 0:
            targets = {line.strip() for line in targets_proc.stdout.splitlines() if line.strip()}
            mime_ext: tuple[str, str] | None = None
            if "image/png" in targets:
                mime_ext = ("image/png", "png")
            elif "image/jpeg" in targets:
                mime_ext = ("image/jpeg", "jpg")
            if mime_ext is not None:
                img_proc = subprocess.run(
                    ["xclip", "-selection", "clipboard", "-t", mime_ext[0], "-o"],
                    capture_output=True,
                )
                if img_proc.returncode == 0 and img_proc.stdout:
                    return _write_attachment_bytes(
                        img_proc.stdout, mime_ext[1], attachments_dir, prefix
                    )

    if sys.platform == "darwin" and not _is_ssh_session():
        return _save_macos_clipboard_image(attachments_dir, prefix)
    return None


def _read_clipboard_text() -> str:
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-paste"):
        proc = subprocess.run(
            ["wl-paste", "--no-newline"],
            text=True,
            capture_output=True,
        )
        if proc.returncode == 0 and proc.stdout:
            return proc.stdout
    if shutil.which("xclip"):
        proc = subprocess.run(
            ["xclip", "-selection", "clipboard", "-o"],
            text=True,
            capture_output=True,
        )
        if proc.returncode == 0 and proc.stdout:
            return proc.stdout
    if sys.platform == "darwin" and not _is_ssh_session() and shutil.which("pbpaste"):
        proc = subprocess.run(["pbpaste"], text=True, capture_output=True)
        if proc.returncode == 0:
            return proc.stdout
    return ""


def _paste_from_clipboard(
    *,
    attachments_dir: Path | None = None,
    attachment_prefix: str = "paste",
    config: OrchardConfig | None = None,
    on_unconsumed: Callable[[bytes], None] | None = None,
) -> str:
    """Resolve clipboard content (image path or text) across Kitty OSC 5522, local, and SSH."""
    want_image = attachments_dir is not None

    # 1. Kitty / Ghostty OSC 5522 (direct over SSH without X11 forwarding).
    if _is_osc5522_terminal():
        state_dir = config.paths.state_dir if config is not None else None
        app_name = f"orchard-{config.context}" if config is not None else "orchard"
        token = _load_or_create_clipboard_token(state_dir)
        osc_unconsumed: list[bytes] = []
        content = _read_clipboard_osc5522(
            want_image=want_image,
            token=token,
            app_name=app_name,
            on_unconsumed=osc_unconsumed.append,
        )
        if osc_unconsumed:
            combined = b"".join(osc_unconsumed)
            if on_unconsumed is not None:
                on_unconsumed(combined)
            # If the user hit Esc/Ctrl-C while waiting on OSC 5522, abort without running fallbacks.
            if content is None and (
                combined == b"\x1b"
                or any(tok in combined for tok in (b"\x03", b"\x1b[99;5u", b"\x1b[27u"))
            ):
                return ""
        if content is not None:
            if content.image_bytes and attachments_dir is not None:
                saved = _write_attachment_bytes(
                    content.image_bytes,
                    content.image_ext or "png",
                    attachments_dir,
                    attachment_prefix,
                )
                return f"{saved} "
            if content.text:
                return content.text

    # 2. Local clipboard (Wayland wl-paste, X11/forwarded xclip, or local macOS pbpaste/pngpaste).
    if attachments_dir is not None:
        saved = _save_clipboard_image(attachments_dir, attachment_prefix)
        if saved is not None:
            return f"{saved} "
    text = _read_clipboard_text()
    if text:
        return text

    # 3. Remote Linux desktop over SSH (useful when running orchard tui inside tmux over SSH).
    if config is not None and config.clipboard.effective_remote_ssh_host:
        remote = _read_clipboard_remote_linux(config, want_image=want_image)
        if remote is not None:
            if remote.image_bytes and attachments_dir is not None:
                saved = _write_attachment_bytes(
                    remote.image_bytes,
                    remote.image_ext or "png",
                    attachments_dir,
                    attachment_prefix,
                )
                return f"{saved} "
            if remote.text:
                return remote.text

    return ""


def paste_clipboard_content(
    config: OrchardConfig,
    *,
    prefix: str = "paste",
    remote_only: bool = False,
) -> str:
    """Resolve clipboard image (saved to attachments) or text for CLI / tmux paste."""
    attachments_dir = config.paths.attachments_dir
    if remote_only:
        if not config.clipboard.effective_remote_ssh_host:
            return ""
        remote = _read_clipboard_remote_linux(config, want_image=True)
        if remote is None:
            return ""
        if remote.image_bytes:
            saved = _write_attachment_bytes(
                remote.image_bytes,
                remote.image_ext or "png",
                attachments_dir,
                prefix,
            )
            return f"{saved} "
        return remote.text
    return _paste_from_clipboard(
        attachments_dir=attachments_dir,
        attachment_prefix=prefix,
        config=config,
    )


def paste_into_tmux_pane(
    pane_id: str,
    text: str,
    *,
    fallback_send_ctrl_v: bool = False,
    context: str | None = None,
) -> bool:
    """Paste `text` into a tmux pane via bracketed paste, or forward C-v on empty fallback.

    Returns True when either clipboard content was pasted or raw C-v fallback succeeded,
    False when clipboard was empty without fallback, and raises AgentError on tmux errors.
    """
    if not shutil.which("tmux"):
        raise AgentError("tmux is required to paste into a tmux pane")
    if not text:
        if not fallback_send_ctrl_v:
            return False
        send = subprocess.run(
            ["tmux", "send-keys", "-t", pane_id, "C-v"],
            text=True,
            capture_output=True,
        )
        if send.returncode != 0:
            raise AgentError(
                f"tmux send-keys to {pane_id!r} failed: {send.stderr.strip() or send.returncode}"
            )
        return True
    prefix = f"orchard-{context}-paste" if context else "orchard-paste"
    buf_name = f"{prefix}-{os.getpid()}-{threading.get_ident()}-{secrets.token_hex(4)}"
    load = subprocess.run(
        ["tmux", "load-buffer", "-b", buf_name, "-"],
        input=text.encode("utf-8"),
        capture_output=True,
    )
    if load.returncode != 0:
        err = load.stderr.decode("utf-8", errors="replace").strip()
        raise AgentError(f"tmux load-buffer failed: {err or load.returncode}")
    paste = subprocess.run(
        ["tmux", "paste-buffer", "-p", "-d", "-b", buf_name, "-t", pane_id],
        capture_output=True,
    )
    if paste.returncode != 0:
        subprocess.run(
            ["tmux", "delete-buffer", "-b", buf_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        err = paste.stderr.decode("utf-8", errors="replace").strip()
        raise AgentError(f"tmux paste-buffer to {pane_id!r} failed: {err or paste.returncode}")
    return True


_CSI_PREFIX_RE = re.compile(r"^\x1b\[[\x30-\x3f]{0,32}[\x20-\x2f]{0,8}\Z")
_CSI_COMPLETE_RE = re.compile(r"^\x1b\[[\x30-\x3f]{0,32}[\x20-\x2f]{0,8}[\x40-\x7e]\Z")
_KITTY_CSI_U_RE = re.compile(
    r"^\x1b\[(\d+)(?::(\d*))?(?::(\d*))?(?:;(\d*)(?::(\d+))?(?:;[\d:]*)?)?u\Z"
)
_MODIFY_OTHER_KEYS_RE = re.compile(r"^\x1b\[27;(\d+);(\d+)~\Z")

_KITTY_MOD_SHIFT = 1
_KITTY_MOD_ALT = 2
_KITTY_MOD_CTRL = 4
_KITTY_MOD_SUPER = 8
_KITTY_MOD_LOCK_MASK = 64 | 128  # CapsLock | NumLock

_EMACS_ALT_LETTERS = frozenset("bfdtulcwy")
_ESC_CONFIRM_TIMEOUT_SECONDS = 2.0
_ESC_CONFIRM_TOOLBAR = " Press Esc again (or Ctrl-C) to cancel "


def _is_printable_codepoint(cp: int) -> bool:
    return 32 <= cp <= 0x10FFFF and not (0x7F <= cp <= 0x9F) and not (0xE000 <= cp <= 0xF8FF)


def _decode_modified_key(
    *,
    codepoint: int,
    raw_modifiers: int = 1,
    shifted_codepoint: int | None = None,
    event_type: int = 1,
) -> str | Keys | tuple[Keys | str, ...]:
    """Translate a Kitty CSI u or xterm modifyOtherKeys event into prompt_toolkit key(s).

    Unrecognized modified keys return ``Keys.Ignore`` so they never split into bare
    ``Keys.Escape`` + raw CSI parameters and accidentally cancel the prompt.
    """
    if event_type == 3:  # Key release event
        return Keys.Ignore

    eff_mods = max(raw_modifiers - 1, 0) & ~_KITTY_MOD_LOCK_MASK

    if codepoint == 27:  # Escape
        return Keys.Escape if eff_mods == 0 else Keys.Ignore

    if codepoint in (127, 8):  # Backspace
        if eff_mods in (0, _KITTY_MOD_SHIFT):
            return Keys.Backspace
        if eff_mods in (
            _KITTY_MOD_ALT,
            _KITTY_MOD_CTRL,
            _KITTY_MOD_ALT | _KITTY_MOD_SHIFT,
            _KITTY_MOD_CTRL | _KITTY_MOD_SHIFT,
        ):
            return (Keys.Escape, Keys.ControlH)  # backward_kill_word
        if eff_mods in (_KITTY_MOD_SUPER, _KITTY_MOD_SUPER | _KITTY_MOD_SHIFT):
            return Keys.ControlU  # unix_line_discard (Cmd+Backspace)
        return Keys.Ignore

    if codepoint == 13:  # Enter / Return
        if eff_mods == 0:
            return Keys.Enter
        if eff_mods in (_KITTY_MOD_SHIFT, _KITTY_MOD_ALT):
            return (Keys.Escape, Keys.Enter)
        return Keys.Ignore

    if codepoint == 9:  # Tab
        if eff_mods == 0:
            return Keys.Tab
        if eff_mods == _KITTY_MOD_SHIFT:
            return Keys.BackTab
        return Keys.Ignore

    if codepoint == 32:  # Space
        if eff_mods in (0, _KITTY_MOD_SHIFT):
            return " "
        return Keys.Ignore

    if eff_mods == _KITTY_MOD_CTRL:
        if 97 <= codepoint <= 122:
            ctrl = ANSI_SEQUENCES.get(chr(codepoint - 96))
            if ctrl is not None:
                return ctrl
        if 65 <= codepoint <= 90:
            ctrl = ANSI_SEQUENCES.get(chr(codepoint - 64))
            if ctrl is not None:
                return ctrl
        if codepoint == 95:  # Ctrl+_ (undo)
            return Keys.ControlUnderscore
        return Keys.Ignore

    if eff_mods == (_KITTY_MOD_CTRL | _KITTY_MOD_SHIFT):
        if codepoint == 95 or shifted_codepoint == 95:
            return Keys.ControlUnderscore
        return Keys.Ignore

    if eff_mods == _KITTY_MOD_ALT:
        if 97 <= codepoint <= 122 and chr(codepoint) in _EMACS_ALT_LETTERS:
            return (Keys.Escape, chr(codepoint))
        return Keys.Ignore

    if eff_mods == 0 and _is_printable_codepoint(codepoint):
        return chr(codepoint)

    if eff_mods == _KITTY_MOD_SHIFT:
        if shifted_codepoint is not None and _is_printable_codepoint(shifted_codepoint):
            return chr(shifted_codepoint)
        if 97 <= codepoint <= 122:
            return chr(codepoint - 32)
        if _is_printable_codepoint(codepoint):
            return chr(codepoint)

    return Keys.Ignore


def _decode_kitty_csi_u(match: re.Match[str]) -> str | Keys | tuple[Keys | str, ...]:
    codepoint = int(match.group(1))
    shifted = int(match.group(2)) if match.group(2) else None
    raw_mods = int(match.group(4)) if match.group(4) else 1
    event_type = int(match.group(5)) if match.group(5) else 1
    return _decode_modified_key(
        codepoint=codepoint,
        raw_modifiers=raw_mods,
        shifted_codepoint=shifted,
        event_type=event_type,
    )


class _PromptVt100Parser(Vt100Parser):
    """VT100 parser extended with Kitty CSI u, xterm modifyOtherKeys, and safe CSI fallback.

    prompt_toolkit's default Vt100Parser splits unrecognized CSI sequences (such as
    Shift+Backspace ``\\x1b[127;2u`` or Option+Backspace ``\\x1b[127;3u`` under Kitty
    keyboard protocol) into ``[Keys.Escape, '[', ...]``. When ``Keys.Escape`` is bound
    to cancel, KeyProcessor backtracks to ``Keys.Escape`` and immediately cancels the
    prompt. This subclass decodes modified keys directly and drops unknown CSI sequences.
    """

    def _is_prefix_of_longer_match(self, prefix: str) -> bool:
        if _IS_PREFIX_OF_LONGER_MATCH_CACHE[prefix]:
            return True
        return bool(_CSI_PREFIX_RE.match(prefix))

    def _get_match(self, prefix: str) -> Any:
        # Check CSI u and xterm modifyOtherKeys BEFORE ANSI_SEQUENCES so e.g.
        # Shift+Enter (`\x1b[27;2;13~`) isn't collapsed to plain Enter by prompt_toolkit.
        m_csi_u = _KITTY_CSI_U_RE.match(prefix)
        if m_csi_u is not None:
            return _decode_kitty_csi_u(m_csi_u)

        m_mok = _MODIFY_OTHER_KEYS_RE.match(prefix)
        if m_mok is not None:
            return _decode_modified_key(
                codepoint=int(m_mok.group(2)),
                raw_modifiers=int(m_mok.group(1)),
            )

        match = super()._get_match(prefix)
        if match is not None:
            return match

        if _CSI_COMPLETE_RE.match(prefix):
            return Keys.Ignore

        return None

    def _call_handler(self, key: Any, insert_text: str) -> None:
        if key == Keys.Ignore:
            return
        if isinstance(key, str) and not isinstance(key, Keys):
            # Decoded printable character (e.g. Shift+Space): pass the decoded text rather
            # than the raw escape sequence so self_insert writes the actual character.
            super()._call_handler(key, key)
            return
        super()._call_handler(key, insert_text)

    def _input_parser_generator(self) -> Generator[None, Any, None]:
        prefix = ""
        retry = False

        while True:
            flush = False
            if retry:
                retry = False
            else:
                c = yield
                if isinstance(c, str):
                    prefix += c
                else:
                    flush = True

            if prefix:
                is_prefix = self._is_prefix_of_longer_match(prefix)
                match = self._get_match(prefix)

                if (flush or not is_prefix) and match:
                    self._call_handler(match, prefix)
                    prefix = ""
                elif (flush or not is_prefix) and not match:
                    found = False
                    retry = True
                    for i in range(len(prefix), 0, -1):
                        match = self._get_match(prefix[:i])
                        if match:
                            self._call_handler(match, prefix[:i])
                            prefix = prefix[i:]
                            found = True
                            break
                    if not found:
                        self._call_handler(prefix[0], prefix[0])
                        prefix = prefix[1:]


def _install_prompt_vt100_parser(inp: Any) -> None:
    """Attach `_PromptVt100Parser` to a prompt_toolkit `Vt100Input` (including pipe inputs)."""
    if hasattr(inp, "vt100_parser") and hasattr(inp, "_buffer"):
        # Capture `inp` (not `inp._buffer.append`) because Vt100Input.read_keys()
        # replaces `inp._buffer` with a fresh list on every read.
        inp.vt100_parser = _PromptVt100Parser(lambda key_press: inp._buffer.append(key_press))


class _PromptCancelGuard:
    """Require a second Esc press to cancel when the prompt buffer already has text."""

    def __init__(
        self,
        *,
        confirm_when_nonempty: bool = True,
        confirm_seconds: float = _ESC_CONFIRM_TIMEOUT_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.confirm_when_nonempty = confirm_when_nonempty
        self.confirm_seconds = confirm_seconds
        self._clock = clock
        self._armed_until: float = 0.0
        self._timer: Any = None
        self._session: PromptSession[str] | None = None

    def attach(self, session: PromptSession[str]) -> None:
        self._session = session
        session.app.key_processor.after_key_press += self._on_after_key_press

    @property
    def is_armed(self) -> bool:
        return self._armed_until > 0.0 and self._clock() <= self._armed_until

    def disarm(self) -> None:
        was_armed = self._armed_until > 0.0
        self._armed_until = 0.0
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._session is not None and self._session.bottom_toolbar is not None:
            self._session.bottom_toolbar = None
            if was_armed:
                self._session.app.invalidate()

    def handle_escape(self, event: Any) -> None:
        if not self.confirm_when_nonempty or not event.current_buffer.text.strip() or self.is_armed:
            self.disarm()
            event.app.exit(exception=KeyboardInterrupt)
            return

        self._armed_until = self._clock() + self.confirm_seconds
        if self._session is not None:
            self._session.bottom_toolbar = _ESC_CONFIRM_TOOLBAR
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        try:
            loop = asyncio.get_running_loop()
            self._timer = loop.call_later(self.confirm_seconds, self.disarm)
        except RuntimeError:
            self._timer = None
        event.app.invalidate()

    def handle_immediate_cancel(self, event: Any) -> None:
        self.disarm()
        event.app.exit(exception=KeyboardInterrupt)

    def _on_after_key_press(self, _sender: Any) -> None:
        if self._armed_until <= 0.0 or self._session is None:
            return
        kp = self._session.app.key_processor
        # Keep armed while waiting on a pending Escape sequence (could be the confirming Esc).
        if kp.key_buffer and kp.key_buffer[0].key == Keys.Escape:
            return
        self.disarm()


def _build_prompt_key_bindings(
    *,
    multiline: bool,
    attachments_dir: Path | None = None,
    attachment_prefix: str = "paste",
    config: OrchardConfig | None = None,
    cancel_guard: _PromptCancelGuard | None = None,
) -> KeyBindings:
    kb = KeyBindings()
    guard = cancel_guard or _PromptCancelGuard(confirm_when_nonempty=False)

    # Do NOT set eager=True: Escape is the prefix of arrow keys, Alt+Enter, and Emacs M- keys.
    # Explicit `(Escape, Any)` prevents any unbound Alt+<key> or `(Escape, Delete)` sequence
    # from backtracking to bare `Escape` and accidentally cancelling the prompt.
    @kb.add(Keys.Escape)
    def _cancel_escape(event: Any) -> None:
        guard.handle_escape(event)

    @kb.add(Keys.Escape, Keys.Escape)
    @kb.add(Keys.ControlC)
    def _cancel_immediate(event: Any) -> None:
        guard.handle_immediate_cancel(event)

    @kb.add(Keys.Escape, Keys.Any)
    def _ignore_unbound_escape(event: Any) -> None:
        pass

    # Ctrl-V (legacy + Kitty CSI u decoded by _PromptVt100Parser): paste image path or text.
    @kb.add(Keys.ControlV)
    def _paste_clipboard(event: Any) -> None:
        unconsumed: list[bytes] = []
        pasted = _paste_from_clipboard(
            attachments_dir=attachments_dir if multiline else None,
            attachment_prefix=attachment_prefix,
            config=config,
            on_unconsumed=unconsumed.append,
        )
        if pasted:
            if not multiline:
                pasted = " ".join(pasted.splitlines()).strip()
            event.current_buffer.insert_text(pasted)
        if unconsumed:
            parser = _PromptVt100Parser(event.app.key_processor.feed)
            parser.feed(b"".join(unconsumed).decode("utf-8", errors="ignore"))
            parser.flush()

    if multiline:

        @kb.add(Keys.Enter)
        def _submit(event: Any) -> None:
            event.current_buffer.validate_and_handle()

        # Shift+Enter / Alt+Enter (decoded to Escape+Enter by _PromptVt100Parser) + Ctrl-J.
        @kb.add(Keys.Escape, Keys.Enter)
        @kb.add(Keys.ControlJ)
        def _newline(event: Any) -> None:
            event.current_buffer.insert_text("\n")

    return kb


def _create_prompt_session(
    *,
    multiline: bool = False,
    attachments_dir: Path | None = None,
    attachment_prefix: str = "paste",
    config: OrchardConfig | None = None,
    confirm_cancel_when_nonempty: bool = True,
    cancel_confirm_seconds: float = _ESC_CONFIRM_TIMEOUT_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    input: Any = None,
    output: Any = None,
) -> tuple[PromptSession[str], _PromptCancelGuard]:
    cancel_guard = _PromptCancelGuard(
        confirm_when_nonempty=confirm_cancel_when_nonempty,
        confirm_seconds=cancel_confirm_seconds,
        clock=clock,
    )
    session: PromptSession[str] = PromptSession(
        key_bindings=_build_prompt_key_bindings(
            multiline=multiline,
            attachments_dir=attachments_dir,
            attachment_prefix=attachment_prefix,
            config=config,
            cancel_guard=cancel_guard,
        ),
        multiline=multiline,
        prompt_continuation="  ... ",
        input=input,
        output=output,
    )
    session.app.ttimeoutlen = 0.08
    session.app.timeoutlen = 0.08
    _install_prompt_vt100_parser(session.app.input)
    cancel_guard.attach(session)
    return session, cancel_guard


def _prompt_line(
    prompt: str,
    *,
    multiline: bool = False,
    attachments_dir: Path | None = None,
    attachment_prefix: str = "paste",
    config: OrchardConfig | None = None,
) -> str | None:
    """Read editable input with cursor navigation; returns None on Esc or Ctrl-C."""
    if not sys.stdin.isatty():
        try:
            return input(prompt)
        except (EOFError, KeyboardInterrupt):
            return None

    session, cancel_guard = _create_prompt_session(
        multiline=multiline,
        attachments_dir=attachments_dir,
        attachment_prefix=attachment_prefix,
        config=config,
    )
    if multiline:
        # Push Kitty keyboard protocol (disambiguate escape codes) so Shift+Enter sends \x1b[13;2u.
        sys.stdout.write("\x1b[>1u")
        sys.stdout.flush()
    try:
        return session.prompt(prompt)
    except (EOFError, KeyboardInterrupt):
        return None
    finally:
        cancel_guard.disarm()
        if multiline:
            sys.stdout.write("\x1b[<u")
            sys.stdout.flush()


def _prompt_spawn_interactive(console: Console, config: OrchardConfig, store: TaskStore) -> str:
    console.print("\n[bold cyan]Spawn new agent task[/bold cyan] (Esc to cancel)")
    raw_slug = _prompt_line("  Slug (e.g. fix-auth-retry): ", config=config)
    if raw_slug is None or not raw_slug.strip():
        return "Cancelled spawn."
    try:
        slug = sanitize_slug(raw_slug)
    except ValueError as exc:
        return f"Spawn error: {exc}"
    if store.get(slug) is not None:
        return f"Task {slug!r} already exists."

    repo_names = config.repo_names()
    if not repo_names:
        return "No repositories configured. Run `orchard repo add <name> <path>` first."
    default_repo = config.default_repo_name()
    if len(repo_names) > 1:
        repos_str = "/".join(repo_names)
        raw_repo = _prompt_line(f"  Repo [{repos_str}] (default {default_repo}): ", config=config)
        if raw_repo is None:
            return "Cancelled spawn."
        repo = raw_repo.strip().lower() or default_repo
        if repo not in repo_names:
            return f"Unknown repo {repo!r}. Choose from {repos_str}."
    else:
        repo = default_repo

    agents = supported_agents(config)
    default_agent = config.defaults.agent
    agents_str = "/".join(agents)
    raw_agent = _prompt_line(f"  Agent [{agents_str}] (default {default_agent}): ", config=config)
    if raw_agent is None:
        return "Cancelled spawn."
    agent = raw_agent.strip().lower() or default_agent
    if agent not in agents:
        return f"Unsupported agent {agent!r}."

    raw_prompt = _prompt_line(
        "  Prompt (Enter: submit, Shift+Enter: newline, Ctrl-V: paste image/text): ",
        multiline=True,
        attachments_dir=config.paths.attachments_dir,
        attachment_prefix=slug,
        config=config,
    )
    if raw_prompt is None:
        return "Cancelled spawn."
    prompt = raw_prompt.strip()
    console.print(f"  [cyan]Creating worktree {slug} ({repo}) and launching {agent}…[/cyan]")
    try:
        wt_path, branch = create_ephemeral_worktree(config, slug, repo=repo)
        from orchard.transfer import lookup_prior_conversation_id

        prior_cid = lookup_prior_conversation_id(agent, wt_path)
        session = spawn_agent_tmux(
            config,
            slug=slug,
            agent=agent,
            branch=branch,
            worktree=wt_path,
            repo=repo,
            prompt=prompt,
        )
        store.save(
            TaskRecord(
                slug=slug,
                agent=agent,
                branch=branch,
                worktree=str(wt_path),
                tmux_session=session,
                prompt=prompt,
                repo=repo,
                status=STATUS_RUNNING,
                prior_conversation_id=prior_cid,
            )
        )
        run_hook(
            config,
            "on_spawn",
            slug=slug,
            repo=repo,
            branch=branch,
            worktree=wt_path,
            status=STATUS_RUNNING,
        )
        if agent == "agy" and is_first_time_slot(config, wt_path):
            console.print(
                f"  [dim]First time using {wt_path.name} — attaching so you can confirm trust "
                "once (Ctrl-b d to return to orchard tui)…[/dim]"
            )
            attach_tmux(session, config_path=config.config_path, context=config.context)
            return f"Spawned {slug} ({agent}) in {wt_path.name} and returned to TUI."
        return f"Spawned {slug} ({agent}) in {wt_path.name}"
    except (WorktreeError, AgentError) as exc:
        return f"Spawn failed: {exc}"


def _remove_task(
    config: OrchardConfig,
    store: TaskStore,
    broker: PoolBroker,
    task: TaskRecord,
    *,
    force: bool = False,
    purge: bool = False,
) -> str:
    try:
        if purge:
            purge_active_task(config, store, broker, task, force=True)
            return f"Purged task {task.slug} permanently."
        _, saved_wip = archive_task(config, store, broker, task, force=force)
        wip_note = " (WIP saved)" if saved_wip else ""
        return f"Archived {task.slug}{wip_note} — press 'a' to view/resume."
    except WorktreeError as exc:
        return f"Archive failed (press d then f to force): {exc}"


def _release_lease_from_tui(console: Console, broker: PoolBroker) -> str:
    status = broker.status()
    held = {slot: lease for slot, lease in status["slots"].items() if lease is not None}
    if not held:
        return "All pool slots are already free."
    console.print("\n[bold yellow]Active leases[/bold yellow]")
    for slot, lease in held.items():
        console.print(f"  - [bold]{slot}[/bold] (pool={lease.pool}, holder={lease.holder})")
    raw_target = _prompt_line("  Slot to force-release (Esc to cancel): ")
    if raw_target is None or not raw_target.strip():
        return "Cancelled lease release."
    target = raw_target.strip()
    if target not in held:
        return f"Slot {target!r} is not currently held."
    broker.release(target, force=True)
    return f"Force-released slot {target}."


def _prompt_new_repo_interactive(
    console: Console, config: OrchardConfig
) -> tuple[OrchardConfig, str]:
    """Interactively create, git-init, optionally publish to GitHub, and register a new repo."""
    console.print(
        f"\n[bold cyan]Create & register new repo in context {config.context}[/bold cyan]"
    )
    console.print("[dim]Esc to cancel.[/dim]")

    raw_name = _prompt_line("  Repo name (e.g. my-idea): ", config=config)
    if raw_name is None or not raw_name.strip():
        return config, "Cancelled new repo."
    name = raw_name.strip().lower()

    default_dir = default_projects_dir(config) / name
    raw_path = _prompt_line(f"  Path [{default_dir}]: ", config=config)
    if raw_path is None:
        return config, "Cancelled new repo."
    target_path = Path(raw_path.strip()).expanduser() if raw_path.strip() else default_dir

    raw_gh = _prompt_line("  Create on GitHub? [none/private/public] (none): ", config=config)
    if raw_gh is None:
        return config, "Cancelled new repo."
    gh_choice = raw_gh.strip().lower()
    gh_vis = ""
    if gh_choice in ("private", "priv", "p"):
        gh_vis = "private"
    elif gh_choice in ("public", "pub"):
        gh_vis = "public"
    elif gh_choice not in ("", "none", "n", "no"):
        return config, f"Invalid GitHub option {gh_choice!r}; expected none, private, or public."

    description = ""
    if gh_vis:
        raw_desc = _prompt_line("  GitHub description (optional): ", config=config)
        if raw_desc is None:
            return config, "Cancelled new repo."
        description = raw_desc.strip()

    try:
        added, gh_note = create_and_register_repo(
            config,
            name,
            path=target_path,
            github_visibility=gh_vis,
            description=description,
        )
        reloaded = load_config(config.config_path)
    except ValueError as exc:
        return config, f"New repo failed: {exc}"

    suffix = f" ({gh_note})" if gh_note else ""
    return reloaded, f"Created & registered repo {added.name} -> {added.path}{suffix}"


def _prompt_transfer_peer(
    console: Console, config: OrchardConfig, direction_label: str
) -> str | None:
    """Prompt for a transfer peer name/index/SSH host; returns None if cancelled."""
    peers = config.known_peers()
    if peers:
        if len(peers) > 1:
            choices = ", ".join(
                f"[{i}] {p.name}" + (f" ({p.ssh_host})" if p.ssh_host != p.name else "")
                for i, p in enumerate(peers, start=1)
            )
            console.print(f"  [dim]Known peers: {rich_escape(choices)}[/dim]")
        default_name = peers[0].name
        raw = _prompt_line(
            f"  {direction_label} peer (default {default_name}, or #/SSH host): ",
            config=config,
        )
        if raw is None:
            return None
        choice = raw.strip()
        if not choice:
            return default_name
        if choice.isdigit():
            idx = int(choice)
            if 1 <= idx <= len(peers):
                return peers[idx - 1].name
            raise ValueError(f"Invalid peer number {choice!r} (choose 1-{len(peers)})")
        return choice

    raw = _prompt_line(
        f"  {direction_label} peer (SSH host alias, e.g. my-server): ",
        config=config,
    )
    if raw is None or not raw.strip():
        return None
    return raw.strip()


def _prompt_yes_no(prompt: str, config: OrchardConfig) -> bool:
    raw = _prompt_line(prompt, config=config)
    return raw is not None and raw.strip().lower() in ("y", "yes")


def _format_transfer_toast(res: Any, arrow: str) -> str:
    details: list[str] = [str(res.conversation_mode)]
    if res.restored_wip:
        details.append("WIP")
    if res.untracked_count:
        details.append(f"{res.untracked_count} untracked")
    slug_label = (
        f"{res.slug} as {res.target_slug}" if res.target_slug != res.slug else res.target_slug
    )
    verb = "Pulled" if res.direction == "pull" else "Transferred"
    suffix = " — Enter to attach" if res.direction == "pull" else ""
    base = f"{verb} {slug_label} {arrow} {res.peer} ({', '.join(details)}){suffix}."
    warnings = [str(w).strip() for w in (getattr(res, "warnings", None) or []) if str(w).strip()]
    if warnings:
        warn_summary = warnings[0]
        if len(warnings) > 1:
            warn_summary = f"{warn_summary} (+{len(warnings) - 1} more)"
        return f"{base} Warning: {warn_summary}"
    return base


_MISSING_AGENT_RE = re.compile(r"Agent binary ['\"]([^'\"]+)['\"] is not installed on PATH")


def _prompt_transfer_recovery(
    console: Console,
    config: OrchardConfig,
    err_msg: str,
    *,
    is_pull: bool,
    force_stop: bool,
    force_replace: bool,
    target_agent: str | None,
    target_slug: str | None,
    target_branch: str | None,
    failed_agents: set[str],
) -> tuple[bool, bool, bool, str | None, str | None, str | None]:
    """Offer inline interactive recovery for common transfer preflight/mid-turn errors.

    Keeps permission to stop a busy source agent (`force_stop`) strictly separate from
    permission to overwrite an existing destination archive/branch (`force_replace`).
    """
    console.print(f"  [yellow]{rich_escape(err_msg)}[/yellow]")

    if "actively executing a turn" in err_msg and not force_stop:
        if _prompt_yes_no("  Agent is mid-turn. Force-stop and transfer anyway? [y/N]: ", config):
            return True, True, force_replace, target_agent, target_slug, target_branch
        return False, force_stop, force_replace, target_agent, target_slug, target_branch

    if "not installed on PATH" in err_msg:
        match = _MISSING_AGENT_RE.search(err_msg)
        if match:
            failed_agents.add(match.group(1).strip().lower())
        elif target_agent:
            failed_agents.add(target_agent.strip().lower())
        all_agents = supported_agents(config)
        pool = [a for a in all_agents if shutil.which(a)] if is_pull else list(all_agents)
        candidates = [a for a in pool if a not in failed_agents]
        if not candidates:
            return False, force_stop, force_replace, target_agent, target_slug, target_branch
        default_agent = (
            config.defaults.agent if config.defaults.agent in candidates else candidates[0]
        )
        agents_str = "/".join(candidates)
        raw = _prompt_line(
            f"  Switch agent via handoff [{agents_str}] (default {default_agent}, Esc to cancel): ",
            config=config,
        )
        if raw is None:
            return False, force_stop, force_replace, target_agent, target_slug, target_branch
        chosen = raw.strip().lower() or default_agent
        if chosen in candidates:
            return True, force_stop, force_replace, chosen, target_slug, target_branch
        return False, force_stop, force_replace, target_agent, target_slug, target_branch

    if ("Archived task " in err_msg or "Branch " in err_msg) and (
        "already exists on " in err_msg
        and "already checked out" not in err_msg
        and not force_replace
    ):
        if _prompt_yes_no(
            "  Destination has an existing archive/branch. Force-replace? [y/N]: ", config
        ):
            return True, force_stop, True, target_agent, target_slug, target_branch
        return False, force_stop, force_replace, target_agent, target_slug, target_branch

    if "already checked out" in err_msg and target_branch is None:
        raw = _prompt_line(
            "  Enter alternate branch name on destination (Esc to cancel): ",
            config=config,
        )
        if raw is not None and raw.strip():
            return True, force_stop, force_replace, target_agent, target_slug, raw.strip()
        return False, force_stop, force_replace, target_agent, target_slug, target_branch

    if "Active task " in err_msg and target_slug is None:
        raw = _prompt_line(
            "  Enter alternate slug (`--as`) on destination (Esc to cancel): ",
            config=config,
        )
        if raw is not None and raw.strip():
            try:
                new_slug = sanitize_slug(raw)
                return True, force_stop, force_replace, target_agent, new_slug, target_branch
            except ValueError:
                return False, force_stop, force_replace, target_agent, target_slug, target_branch

    return False, force_stop, force_replace, target_agent, target_slug, target_branch


def _transfer_push_from_tui(console: Console, config: OrchardConfig, task: TaskRecord) -> str:
    """Interactively push a selected local task (active or archived) to a peer."""
    import orchard.transfer as transfer_mod

    TransferError = transfer_mod.TransferError
    push_fn = getattr(transfer_mod, "push_task_to_peer", None) or transfer_mod.push_task

    console.print(
        f"\n[bold cyan]Transfer task -> peer[/bold cyan] "
        f"[bold]{rich_escape(task.slug)}[/bold] ({rich_escape(task.repo)}, "
        f"{rich_escape(task.agent)}) [dim](Esc to cancel)[/dim]"
    )
    try:
        peer_name = _prompt_transfer_peer(console, config, "Destination")
    except ValueError as exc:
        return f"Transfer failed: {exc}"
    if peer_name is None:
        return "Cancelled transfer."

    force_stop = False
    force_replace = False
    target_agent: str | None = None
    target_slug: str | None = None
    target_branch: str | None = None
    failed_agents: set[str] = set()
    for _ in range(6):
        console.print(
            f"  [cyan]Transferring {rich_escape(task.slug)} -> {rich_escape(peer_name)}…[/cyan]"
        )
        try:
            res = push_fn(
                config,
                task.slug,
                peer_name,
                target_slug=target_slug,
                target_branch=target_branch,
                target_agent=target_agent,
                force_stop=force_stop,
                force_replace=force_replace,
            )
            return _format_transfer_toast(res, "->")
        except (TransferError, WorktreeError, AgentError, ValueError, KeyError) as exc:
            (
                retry,
                force_stop,
                force_replace,
                target_agent,
                target_slug,
                target_branch,
            ) = _prompt_transfer_recovery(
                console,
                config,
                str(exc),
                is_pull=False,
                force_stop=force_stop,
                force_replace=force_replace,
                target_agent=target_agent,
                target_slug=target_slug,
                target_branch=target_branch,
                failed_agents=failed_agents,
            )
            if not retry:
                return f"Transfer failed: {exc}"
    return "Transfer aborted after repeated retries."


def _transfer_pull_from_tui(console: Console, config: OrchardConfig) -> tuple[str, str | None]:
    """Interactively pick and pull a remote task from a peer onto this machine."""
    import orchard.transfer as transfer_mod

    TransferError = transfer_mod.TransferError
    list_remote_tasks = transfer_mod.list_remote_tasks
    pull_fn = getattr(transfer_mod, "pull_task_from_peer", None) or transfer_mod.pull_task

    console.print("\n[bold cyan]Pull task <- peer[/bold cyan] [dim](Esc to cancel)[/dim]")
    try:
        peer_name = _prompt_transfer_peer(console, config, "Source")
    except ValueError as exc:
        return f"Pull failed: {exc}", None
    if peer_name is None:
        return "Cancelled pull.", None

    console.print(f"  [cyan]Fetching tasks from {rich_escape(peer_name)}…[/cyan]")
    chosen_slug: str | None = None
    try:
        listing = list_remote_tasks(config, peer_name)
    except (TransferError, ValueError, KeyError) as exc:
        err_str = str(exc)
        if "_transfer-list" in err_str and "invalid choice" in err_str:
            raw_slug = _prompt_line(
                f"  Peer {peer_name} doesn't support listing yet. Task slug to pull: ",
                config=config,
            )
            if raw_slug is None or not raw_slug.strip():
                return "Cancelled pull.", None
            chosen_slug = raw_slug.strip()
        else:
            return f"Pull failed: {exc}", None

    if chosen_slug is None:
        active_items: list[dict[str, Any]] = list(listing.get("active", []))
        archived_items: list[dict[str, Any]] = list(listing.get("archived", []))[:10]
        combined = active_items + archived_items
        if not combined:
            return f"No tasks found on {peer_name}.", None

        idx = 1
        if active_items:
            console.print(f"  [bold]Active on {rich_escape(peer_name)}:[/bold]")
            for item in active_items:
                slug_s = rich_escape(str(item.get("slug", "")))
                repo_s = rich_escape(str(item.get("repo", "")))
                agent_s = rich_escape(str(item.get("agent", "")))
                status_s = rich_escape(str(item.get("status", "")))
                msg_raw = str(item.get("message") or item.get("prompt") or "").replace("\n", " ")
                msg_s = rich_escape(msg_raw[:44])
                console.print(
                    f"    [bold cyan][{idx}][/bold cyan] {slug_s:<22} "
                    f"[dim]{repo_s} · {agent_s} · {status_s}[/dim]  {msg_s}"
                )
                idx += 1
        if archived_items:
            console.print(f"  [bold dim]Archived on {rich_escape(peer_name)}:[/bold dim]")
            for item in archived_items:
                slug_s = rich_escape(str(item.get("slug", "")))
                repo_s = rich_escape(str(item.get("repo", "")))
                agent_s = rich_escape(str(item.get("agent", "")))
                msg_raw = str(item.get("message") or item.get("prompt") or "").replace("\n", " ")
                msg_s = rich_escape(msg_raw[:44])
                console.print(
                    f"    [dim][{idx}] {slug_s:<22} {repo_s} · {agent_s} · archived  {msg_s}[/dim]"
                )
                idx += 1

        raw_pick = _prompt_line("  Task # or slug to pull (Esc to cancel): ", config=config)
        if raw_pick is None or not raw_pick.strip():
            return "Cancelled pull.", None
        pick = raw_pick.strip()
        if pick.isdigit():
            num = int(pick)
            if 1 <= num <= len(combined):
                chosen_slug = str(combined[num - 1].get("slug", "")).strip()
            else:
                return f"Invalid task number {pick!r} (choose 1-{len(combined)}).", None
        else:
            chosen_slug = pick

    if not chosen_slug:
        return "Cancelled pull.", None

    force_stop = False
    force_replace = False
    target_agent: str | None = None
    target_slug: str | None = None
    target_branch: str | None = None
    failed_agents: set[str] = set()
    for _ in range(6):
        console.print(
            f"  [cyan]Pulling {rich_escape(chosen_slug)} <- {rich_escape(peer_name)}…[/cyan]"
        )
        try:
            res = pull_fn(
                config,
                chosen_slug,
                peer_name,
                target_slug=target_slug,
                target_branch=target_branch,
                target_agent=target_agent,
                force_stop=force_stop,
                force_replace=force_replace,
            )
            return _format_transfer_toast(res, "<-"), res.target_slug
        except (TransferError, WorktreeError, AgentError, ValueError, KeyError) as exc:
            (
                retry,
                force_stop,
                force_replace,
                target_agent,
                target_slug,
                target_branch,
            ) = _prompt_transfer_recovery(
                console,
                config,
                str(exc),
                is_pull=True,
                force_stop=force_stop,
                force_replace=force_replace,
                target_agent=target_agent,
                target_slug=target_slug,
                target_branch=target_branch,
                failed_agents=failed_agents,
            )
            if not retry:
                return f"Pull failed: {exc}", None
    return "Pull aborted after repeated retries.", None


def run_tui(
    config: OrchardConfig,
    *,
    refresh_seconds: float = 2.0,
    include_remote: bool = True,
    mobile: bool | None = None,
    mobile_host: str | None = None,
    mobile_port: int | None = None,
) -> None:
    console = Console()
    store = TaskStore(config)
    mon_store = MonitorStore(config)
    broker = PoolBroker(config)
    state_lock = threading.Lock()
    stop_event = threading.Event()
    force_refresh_event = threading.Event()
    paused_event = threading.Event()

    mobile_server: Any = None
    mobile_url = ""
    toast = ""
    want_mobile = config.mobile.enabled if mobile is None else mobile
    if want_mobile:
        import orchard.mobile as mobile_mod

        MobileServerError = getattr(mobile_mod, "MobileServerError", RuntimeError)
        start_bg = (
            getattr(mobile_mod, "start_mobile_server_background", None)
            or mobile_mod.start_mobile_server
        )

        try:
            res = start_bg(
                config,
                host=mobile_host,
                port=mobile_port,
                refresh_seconds=refresh_seconds,
                include_remote=include_remote,
            )
            mobile_server = res[0] if isinstance(res, tuple) else res
            urls = mobile_server.access_urls()
            mobile_url = urls[0] if urls else ""
        except MobileServerError as exc:
            toast = f"Mobile server unavailable: {exc}"

    def _load_monitors() -> list[tuple[MonitorConfig, MonitorState]]:
        return [(mon, mon_store.get(name)) for name, mon in config.monitors.items()]

    # Snapshot updated off-thread so keypresses never block on tmux or SSH.
    snap: dict[str, Any] = {
        "local_mem": read_local_memory(),
        "remote_mems": [],
        "tasks": store.list_all(),
        "archived": store.list_archived(),
        "monitors": _load_monitors(),
        "live_sessions": _list_live_tmux_sessions(),
        "pool_status": broker.status(),
        "pending_removals": set(),
        "bg_toast": "",
        "version": 0,
    }
    selected_idx = 0
    selected_slug: str | None = None
    inbox_scroll = 0
    archive_idx = 0
    archive_scroll = 0
    monitor_idx = 0
    show_monitor_log = False
    view_mode = "inbox"  # "inbox" | "archive" | "monitors"
    archive_query = ""
    searching_archive = False
    confirm_remove: TaskRecord | None = None
    confirm_purge_archived: TaskRecord | None = None

    def _poll_once(
        last_remote: float, prev_remotes: list[HostMemory]
    ) -> tuple[float, list[HostMemory]]:
        now = time.time()
        for newly_idle in poll_agent_activity(config, now=now):
            notify_for_status(newly_idle, config=config)
        sync_persistent_monitors(config, now=now)
        local_mem = read_local_memory()
        remote_mems = prev_remotes
        if include_remote and (now - last_remote >= 15.0 or not remote_mems):
            remote_mems = read_remote_hosts_memory(config)
            last_remote = now
        new_tasks = store.list_all()
        new_archived = store.list_archived()
        new_monitors = _load_monitors()
        live_sessions = _list_live_tmux_sessions()
        pool_status = broker.status()
        with state_lock:
            pending = set(snap["pending_removals"])
            snap["local_mem"] = local_mem
            snap["remote_mems"] = remote_mems
            snap["tasks"] = [t for t in new_tasks if t.slug not in pending]
            snap["archived"] = new_archived
            snap["monitors"] = new_monitors
            snap["live_sessions"] = live_sessions
            snap["pool_status"] = pool_status
            snap["version"] += 1
        return last_remote, remote_mems

    def _bg_poller() -> None:
        last_remote = 0.0
        remote_mems: list[HostMemory] = []
        while not stop_event.is_set():
            if not paused_event.is_set():
                try:
                    last_remote, remote_mems = _poll_once(last_remote, remote_mems)
                except Exception:
                    pass
            force_refresh_event.wait(timeout=refresh_seconds)
            force_refresh_event.clear()

    poller = threading.Thread(target=_bg_poller, name="orchard-tui-poller", daemon=True)
    poller.start()

    def current_tasks() -> list[TaskRecord]:
        with state_lock:
            return list(snap["tasks"])

    def current_archived() -> list[TaskRecord]:
        with state_lock:
            return list(snap["archived"])

    def current_monitors() -> list[tuple[MonitorConfig, MonitorState]]:
        with state_lock:
            return list(snap["monitors"])

    def _sync_snap_local() -> None:
        new_tasks = store.list_all()
        new_archived = store.list_archived()
        new_monitors = _load_monitors()
        live_sessions = _list_live_tmux_sessions()
        pool_status = broker.status()
        with state_lock:
            pending = set(snap["pending_removals"])
            snap["tasks"] = [t for t in new_tasks if t.slug not in pending]
            snap["archived"] = new_archived
            snap["monitors"] = new_monitors
            snap["live_sessions"] = live_sessions
            snap["pool_status"] = pool_status
            snap["version"] += 1

    def _start_async_monitor_run(mon: MonitorConfig) -> None:
        def _worker() -> None:
            try:
                st = run_monitor_once(config, mon)
                msg = f"Monitor {mon.name} -> {st.status}: {st.last_summary}"
            except Exception as exc:
                msg = f"Monitor {mon.name} failed: {exc}"
            _sync_snap_local()
            with state_lock:
                snap["bg_toast"] = msg
                snap["version"] += 1

        threading.Thread(target=_worker, name=f"orchard-mon-{mon.name}", daemon=True).start()

    def _start_async_remove(task: TaskRecord, *, force: bool, purge: bool) -> None:
        with state_lock:
            snap["pending_removals"].add(task.slug)
            snap["tasks"] = [t for t in snap["tasks"] if t.slug != task.slug]
            snap["version"] += 1

        def _worker() -> None:
            result_msg = _remove_task(config, store, broker, task, force=force, purge=purge)
            new_tasks = store.list_all()
            new_archived = store.list_archived()
            live_sessions = _list_live_tmux_sessions()
            pool_status = broker.status()
            with state_lock:
                snap["pending_removals"].discard(task.slug)
                pending = set(snap["pending_removals"])
                snap["tasks"] = [t for t in new_tasks if t.slug not in pending]
                snap["archived"] = new_archived
                snap["live_sessions"] = live_sessions
                snap["pool_status"] = pool_status
                snap["bg_toast"] = result_msg
                snap["version"] += 1

        threading.Thread(target=_worker, name=f"orchard-rm-{task.slug}", daemon=True).start()

    def _inbox_max_rows(pool_status: dict[str, Any]) -> int:
        # Reserve lines for header (1), memory panel (4), pools table (5 + slots + waiters),
        # inbox header/borders (4), footer (2), and optional confirm/toast (5).
        pool_rows = len(pool_status.get("slots", {})) + len(pool_status.get("waiters", []))
        extra = 5 if confirm_remove is not None else 2
        chrome = 1 + 4 + (5 + pool_rows) + 4 + extra
        return max(4, console.size.height - chrome)

    def _archive_max_rows() -> int:
        extra = 5 if (searching_archive or confirm_purge_archived is not None) else 2
        chrome = 1 + 4 + 4 + extra
        return max(4, console.size.height - chrome)

    def _build_header() -> Text:
        return Text.assemble(
            ("orchard", "bold cyan"),
            ("  context: ", "dim"),
            (config.context, "bold green"),
            (f"  [{view_mode}]", "dim"),
        )

    def render() -> Group:
        nonlocal selected_idx, selected_slug, inbox_scroll, archive_idx, archive_scroll, monitor_idx
        now = time.time()
        with state_lock:
            local_mem = snap["local_mem"]
            remote_mems = list(snap["remote_mems"])
            tasks = list(snap["tasks"])
            archived = list(snap["archived"])
            monitors = list(snap["monitors"])
            live_sessions = set(snap["live_sessions"])
            pool_status = snap["pool_status"]

        if tasks:
            if selected_slug is not None:
                found = next((i for i, t in enumerate(tasks) if t.slug == selected_slug), None)
                if found is not None:
                    selected_idx = found
                else:
                    selected_idx = max(0, min(selected_idx, len(tasks) - 1))
                    selected_slug = tasks[selected_idx].slug
            else:
                selected_idx = max(0, min(selected_idx, len(tasks) - 1))
                selected_slug = tasks[selected_idx].slug
        else:
            selected_idx = 0
            selected_slug = None

        if view_mode == "monitors":
            monitor_idx = max(0, min(monitor_idx, len(monitors) - 1)) if monitors else 0
            keys = Text(
                "↑/↓: select • r: run now • o: toggle observe/active • p: pause/resume "
                "• c: reset cooldown • Enter: attach/logs • m/Esc: inbox • q: quit",
                style="dim",
            )
            parts: list[Any] = [
                _build_header(),
                build_memory_panel(local_mem, remote_mems),
                build_monitors_table(
                    monitors,
                    now,
                    selected_idx=monitor_idx if monitors else None,
                    live_sessions=live_sessions,
                ),
                keys,
            ]
            if show_monitor_log and monitors:
                sel_mon, sel_st = monitors[monitor_idx]
                tail = mon_store.tail_log(sel_mon.name, lines=10) or "(no logs yet)"
                parts.append(
                    Panel(
                        tail,
                        title=f"Recent log: {sel_mon.name} (state: {sel_st.status})",
                        border_style="cyan",
                        expand=True,
                    )
                )
            elif toast:
                parts.append(Text(f"▸ {toast}", style="bold cyan"))
            return Group(*parts)

        if view_mode == "archive":
            filtered_archived = filter_tasks(archived, archive_query)
            archive_idx = (
                max(0, min(archive_idx, len(filtered_archived) - 1)) if filtered_archived else 0
            )
            max_rows = _archive_max_rows()
            archive_scroll = _clamp_scroll(
                archive_idx, archive_scroll, len(filtered_archived), max_rows
            )
            keys = Text(
                "↑/↓ PgUp/PgDn: scroll • /: search • Enter: resume • t/T: push/pull • d: purge "
                "• a/Esc: inbox • q: quit",
                style="dim",
            )
            parts = [
                _build_header(),
                build_memory_panel(local_mem, remote_mems),
                build_archive_table(
                    filtered_archived,
                    now,
                    selected_idx=archive_idx if filtered_archived else None,
                    query=archive_query,
                    total_count=len(archived),
                    scroll_offset=archive_scroll,
                    max_rows=max_rows,
                ),
                keys,
            ]
            if searching_archive:
                parts.append(
                    Panel(
                        f"/ {archive_query}▌   [dim](Enter: apply • Esc: clear)[/dim]",
                        title="Search Archive (slug & prompt)",
                        border_style="cyan",
                        expand=True,
                    )
                )
            elif confirm_purge_archived is not None:
                parts.append(
                    Panel(
                        f"Permanently purge [bold]{confirm_purge_archived.slug}[/bold] "
                        f"and delete branch [bold]{confirm_purge_archived.branch}[/bold]?\n"
                        "[bold red][y][/bold red] purge permanently   "
                        "[bold][n / Esc][/bold] cancel",
                        title="Confirm Purge",
                        border_style="red",
                        expand=True,
                    )
                )
            elif toast:
                parts.append(Text(f"▸ {toast}", style="bold cyan"))
            return Group(*parts)

        max_rows = _inbox_max_rows(pool_status)
        if monitors:
            max_rows = max(4, max_rows - 1)
        if mobile_url:
            max_rows = max(4, max_rows - 1)
        inbox_scroll = _clamp_scroll(selected_idx, inbox_scroll, len(tasks), max_rows)
        arch_hint = f"a: archive ({len(archived)})" if archived else "a: archive"
        mon_hint = f" • m: monitors ({len(monitors)})" if monitors else ""
        keys = Text(
            f"↑/↓ PgUp/PgDn: scroll • Enter: attach • n: spawn • R: new repo "
            f"• t/T: push/pull • d: archive • {arch_hint}{mon_hint} • l: lease • r: reap • q: quit",
            style="dim",
        )
        parts = [
            _build_header(),
            build_memory_panel(local_mem, remote_mems),
            build_tasks_table(
                tasks,
                now,
                selected_idx=selected_idx if tasks else None,
                live_sessions=live_sessions,
                scroll_offset=inbox_scroll,
                max_rows=max_rows,
            ),
        ]
        mon_strip = build_monitors_strip(monitors)
        if mon_strip is not None:
            parts.append(mon_strip)
        parts.extend([build_pools_table(pool_status), keys])
        if mobile_url:
            parts.append(Text.assemble(("Mobile: ", "bold green"), (mobile_url, "cyan")))
        if confirm_remove is not None:
            parts.append(
                Panel(
                    f"Archive [bold]{confirm_remove.slug}[/bold] ({confirm_remove.worktree})?\n"
                    "[bold green][y][/bold green] archive (resumable)   "
                    "[bold yellow][f][/bold yellow] force-archive (save WIP)   "
                    "[bold red][p][/bold red] purge permanently   "
                    "[bold][n / Esc][/bold] cancel",
                    title="Archive / Remove Task",
                    border_style="red",
                    expand=True,
                )
            )
        elif toast:
            parts.append(Text(f"▸ {toast}", style="bold cyan"))
        return Group(*parts)

    is_tty = sys.stdin.isatty()
    fd = sys.stdin.fileno() if is_tty else -1
    old_termios = termios.tcgetattr(fd) if is_tty else None
    last_seen_version = -1

    try:
        while True:
            set_terminal_title(f"orchard ({config.context})")
            action: str | None = None
            resumed_target: TaskRecord | None = None
            transfer_target: TaskRecord | None = None
            monitor_attach_session: str = ""
            paused_event.clear()
            force_refresh_event.set()
            if is_tty:
                termios.tcflush(fd, termios.TCIFLUSH)
                tty.setcbreak(fd)
            try:
                # Disable Rich's background auto-refresh timer so idle sessions don't
                # stream redundant full-screen ANSI frames over SSH; we redraw explicitly
                # on snapshot changes, terminal resizes, and keypresses.
                with Live(render(), console=console, auto_refresh=False, screen=True) as live:
                    last_size = console.size
                    while True:
                        with state_lock:
                            ver = int(snap["version"])
                            bg_msg = str(snap["bg_toast"])
                            if bg_msg:
                                toast = bg_msg
                                snap["bg_toast"] = ""
                        cur_size = console.size
                        if ver != last_seen_version or cur_size != last_size:
                            last_seen_version = ver
                            last_size = cur_size
                            live.update(render(), refresh=True)
                        if not is_tty:
                            time.sleep(refresh_seconds)
                            continue
                        key = _read_key(0.05)
                        if key is None:
                            continue

                        # Monitors view key handling
                        if view_mode == "monitors":
                            monitors_list = current_monitors()
                            if key in ("q", "CTRL_C"):
                                return
                            if key in ("m", "ESC"):
                                view_mode = "inbox"
                                show_monitor_log = False
                                live.update(render(), refresh=True)
                            elif key in ("UP", "k") and monitors_list:
                                monitor_idx = (monitor_idx - 1) % len(monitors_list)
                                live.update(render(), refresh=True)
                            elif key in ("DOWN", "j") and monitors_list:
                                monitor_idx = (monitor_idx + 1) % len(monitors_list)
                                live.update(render(), refresh=True)
                            elif key == "r" and monitors_list:
                                sel_mon, _ = monitors_list[monitor_idx]
                                toast = f"Running monitor {sel_mon.name}…"
                                _start_async_monitor_run(sel_mon)
                                live.update(render(), refresh=True)
                            elif key == "p" and monitors_list:
                                sel_mon, sel_st = monitors_list[monitor_idx]
                                sel_st.paused = not sel_st.paused
                                sel_st.status = (
                                    MON_STATUS_PAUSED if sel_st.paused else MON_STATUS_IDLE
                                )
                                mon_store.save(sel_st)
                                toast = (
                                    f"{'Paused' if sel_st.paused else 'Resumed'} {sel_mon.name}."
                                )
                                _sync_snap_local()
                                live.update(render(), refresh=True)
                            elif key == "o" and monitors_list:
                                sel_mon, sel_st = monitors_list[monitor_idx]
                                cur_mode = sel_st.effective_mode(sel_mon)
                                next_mode = "active" if cur_mode == "observe" else "observe"
                                set_monitor_mode(mon_store, sel_mon.name, next_mode)
                                toast = f"Monitor {sel_mon.name} mode -> {next_mode}."
                                _sync_snap_local()
                                live.update(render(), refresh=True)
                            elif key == "c" and monitors_list:
                                sel_mon, sel_st = monitors_list[monitor_idx]
                                sel_st.cooldown_until = 0.0
                                sel_st.last_dedup_key = ""
                                sel_st.seen_ids = []
                                sel_st.spawn_timestamps = []
                                mon_store.save(sel_st)
                                toast = f"Cleared cooldown & seen state for {sel_mon.name}."
                                _sync_snap_local()
                                live.update(render(), refresh=True)
                            elif key == "ENTER" and monitors_list:
                                sel_mon, sel_st = monitors_list[monitor_idx]
                                with state_lock:
                                    live_sess = set(snap["live_sessions"])
                                attach_target = ""
                                if (
                                    sel_st.persistent_session
                                    and sel_st.persistent_session in live_sess
                                ):
                                    attach_target = sel_st.persistent_session
                                elif sel_st.active_task_slug:
                                    t_rec = store.get(sel_st.active_task_slug)
                                    if t_rec and t_rec.tmux_session in live_sess:
                                        attach_target = t_rec.tmux_session
                                if attach_target:
                                    monitor_attach_session = attach_target
                                    action = "ATTACH_MONITOR"
                                    break
                                show_monitor_log = not show_monitor_log
                                live.update(render(), refresh=True)
                            continue

                        # Archive view key handling
                        if view_mode == "archive":
                            all_archived = current_archived()
                            archived = filter_tasks(all_archived, archive_query)
                            if searching_archive:
                                if key == "ENTER":
                                    searching_archive = False
                                elif key in ("ESC", "CTRL_C"):
                                    searching_archive = False
                                    archive_query = ""
                                    archive_idx = 0
                                elif key == "BACKSPACE":
                                    archive_query = archive_query[:-1]
                                    archive_idx = 0
                                elif len(key) == 1 and key.isprintable():
                                    archive_query += key
                                    archive_idx = 0
                                live.update(render(), refresh=True)
                                continue
                            if confirm_purge_archived is not None:
                                if key in ("y", "Y"):
                                    target_p = confirm_purge_archived
                                    confirm_purge_archived = None
                                    purge_archived_task(config, store, target_p)
                                    toast = f"Purged archived task {target_p.slug}."
                                    _sync_snap_local()
                                    live.update(render(), refresh=True)
                                elif key in ("n", "N", "ESC", "CTRL_C", "q"):
                                    confirm_purge_archived = None
                                    toast = "Cancelled purge."
                                    live.update(render(), refresh=True)
                                continue
                            if key in ("q", "CTRL_C"):
                                return
                            if key == "/":
                                searching_archive = True
                                live.update(render(), refresh=True)
                            elif key == "ESC" and archive_query:
                                archive_query = ""
                                archive_idx = 0
                                live.update(render(), refresh=True)
                            elif key in ("a", "ESC"):
                                view_mode = "inbox"
                                archive_query = ""
                                live.update(render(), refresh=True)
                            elif key in ("UP", "k") and archived:
                                archive_idx = (archive_idx - 1) % len(archived)
                                live.update(render(), refresh=True)
                            elif key in ("DOWN", "j") and archived:
                                archive_idx = (archive_idx + 1) % len(archived)
                                live.update(render(), refresh=True)
                            elif key == "PGUP" and archived:
                                archive_idx = max(0, archive_idx - _archive_max_rows())
                                live.update(render(), refresh=True)
                            elif key == "PGDN" and archived:
                                archive_idx = min(
                                    len(archived) - 1, archive_idx + _archive_max_rows()
                                )
                                live.update(render(), refresh=True)
                            elif key == "d" and archived:
                                confirm_purge_archived = archived[archive_idx]
                                live.update(render(), refresh=True)
                            elif key == "t" and archived:
                                transfer_target = archived[archive_idx]
                                action = "TRANSFER_PUSH"
                                break
                            elif key == "T":
                                action = "T"
                                break
                            elif key == "ENTER" and archived:
                                target_r = archived[archive_idx]
                                toast = f"Resuming {target_r.slug}…"
                                live.update(render(), refresh=True)
                                try:
                                    resumed_task, restored_wip = resume_archived_task(
                                        config, store, target_r.slug
                                    )
                                    wip_note = " (WIP restored)" if restored_wip else ""
                                    toast = f"Resumed {target_r.slug}{wip_note}."
                                    archive_query = ""
                                    view_mode = "inbox"
                                    resumed_target = resumed_task
                                    action = "ATTACH_RESUMED"
                                    _sync_snap_local()
                                    break
                                except (WorktreeError, AgentError, ValueError, KeyError) as exc:
                                    toast = f"Resume failed: {exc}"
                                _sync_snap_local()
                                live.update(render(), refresh=True)
                            continue

                        # Inbox view key handling
                        tasks = current_tasks()
                        if confirm_remove is not None:
                            if key in ("y", "Y", "f", "F", "p", "P"):
                                target_rm = confirm_remove
                                force_rm = key in ("f", "F")
                                purge_rm = key in ("p", "P")
                                confirm_remove = None
                                verb = "Purging" if purge_rm else "Archiving"
                                toast = f"{verb} {target_rm.slug} in background…"
                                _start_async_remove(target_rm, force=force_rm, purge=purge_rm)
                                live.update(render(), refresh=True)
                            elif key in ("n", "N", "ESC", "CTRL_C", "q"):
                                confirm_remove = None
                                toast = "Cancelled."
                                live.update(render(), refresh=True)
                            continue
                        if key in ("q", "CTRL_C"):
                            return
                        if key == "a":
                            view_mode = "archive"
                            _sync_snap_local()
                            live.update(render(), refresh=True)
                        elif key == "m":
                            view_mode = "monitors"
                            _sync_snap_local()
                            live.update(render(), refresh=True)
                        elif key in ("UP", "k") and tasks:
                            selected_idx = (selected_idx - 1) % len(tasks)
                            selected_slug = tasks[selected_idx].slug
                            live.update(render(), refresh=True)
                        elif key in ("DOWN", "j") and tasks:
                            selected_idx = (selected_idx + 1) % len(tasks)
                            selected_slug = tasks[selected_idx].slug
                            live.update(render(), refresh=True)
                        elif key == "PGUP" and tasks:
                            with state_lock:
                                step = _inbox_max_rows(snap["pool_status"])
                            selected_idx = max(0, selected_idx - step)
                            selected_slug = tasks[selected_idx].slug
                            live.update(render(), refresh=True)
                        elif key == "PGDN" and tasks:
                            with state_lock:
                                step = _inbox_max_rows(snap["pool_status"])
                            selected_idx = min(len(tasks) - 1, selected_idx + step)
                            selected_slug = tasks[selected_idx].slug
                            live.update(render(), refresh=True)
                        elif key == "d":
                            if not tasks:
                                toast = "No task selected."
                            else:
                                confirm_remove = tasks[selected_idx]
                            live.update(render(), refresh=True)
                        elif key == "r":
                            rep = reap_all(config)
                            toast = (
                                f"Reaped {len(rep.reaped_leases)} lease(s), "
                                f"{len(rep.stopped_tasks)} dead task(s), "
                                f"{len(rep.cleaned_monitor_tasks)} monitor task(s)."
                            )
                            force_refresh_event.set()
                            live.update(render(), refresh=True)
                        elif key in ("ENTER", "l", "n", "R", "t", "T"):
                            action = key
                            break
            finally:
                paused_event.set()
                if old_termios is not None:
                    termios.tcsetattr(fd, termios.TCSADRAIN, old_termios)

            tasks = current_tasks()
            focus_slug: str | None = None
            if action == "ATTACH_MONITOR" and monitor_attach_session:
                try:
                    attach_tmux(
                        monitor_attach_session,
                        config_path=config.config_path,
                        context=config.context,
                    )
                    sync_persistent_monitors(config)
                    toast = f"Detached from {monitor_attach_session}."
                except AgentError as exc:
                    toast = str(exc)
            elif action == "ATTACH_RESUMED" and resumed_target is not None:
                focus_slug = resumed_target.slug
                try:
                    attach_tmux(
                        resumed_target.tmux_session,
                        title=resumed_target.slug,
                        config_path=config.config_path,
                        context=config.context,
                    )
                    toast = f"Detached from {resumed_target.slug}."
                except AgentError as exc:
                    toast = str(exc)
            elif action == "ENTER":
                if not tasks:
                    toast = "No task selected."
                else:
                    target = tasks[selected_idx]
                    focus_slug = target.slug
                    try:
                        fresh = store.get(target.slug) or target
                        revived = False
                        if not tmux_session_exists(fresh.tmux_session):
                            console.print(
                                f"[cyan]Session {fresh.tmux_session} is dead — "
                                f"resuming {fresh.slug} ({fresh.agent})…[/cyan]"
                            )
                            fresh = revive_dead_task(config, store, fresh)
                            revived = True
                        attach_tmux(
                            fresh.tmux_session,
                            title=fresh.slug,
                            config_path=config.config_path,
                            context=config.context,
                        )
                        toast = (
                            f"Resumed & detached from {fresh.slug}."
                            if revived
                            else f"Detached from {fresh.slug}."
                        )
                    except (AgentError, WorktreeError) as exc:
                        toast = str(exc)
            elif action == "l":
                toast = _release_lease_from_tui(console, broker)
            elif action == "n":
                toast = _prompt_spawn_interactive(console, config, store)
            elif action == "R":
                config, toast = _prompt_new_repo_interactive(console, config)
                if mobile_server is not None:
                    mobile_server.hub.config = config
                force_refresh_event.set()
            elif action == "TRANSFER_PUSH" and transfer_target is not None:
                toast = _transfer_push_from_tui(console, config, transfer_target)
            elif action == "t":
                if not tasks:
                    toast = "No task selected."
                else:
                    target = tasks[selected_idx]
                    toast = _transfer_push_from_tui(console, config, target)
            elif action == "T":
                toast, pulled_slug = _transfer_pull_from_tui(console, config)
                if pulled_slug is not None:
                    view_mode = "inbox"
                    archive_query = ""
                    focus_slug = pulled_slug

            _sync_snap_local()
            if focus_slug is not None:
                selected_slug = focus_slug
                refreshed = current_tasks()
                for idx, t in enumerate(refreshed):
                    if t.slug == focus_slug:
                        selected_idx = idx
                        break
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        if mobile_server is not None:
            try:
                mobile_server.shutdown()
                mobile_server.server_close()
            except Exception:
                pass
        if old_termios is not None:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_termios)
