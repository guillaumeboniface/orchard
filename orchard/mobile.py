"""Mobile-responsive web client & API server for Orchard over Tailscale."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import html
import ipaddress
import json
import os
import plistlib
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from orchard.agents import (
    AgentError,
    spawn_agent_tmux,
    supported_agents,
    tmux_session_exists,
)
from orchard.broker import URGENT, BrokerError, Lease, PoolBroker
from orchard.config import MonitorConfig, OrchardConfig
from orchard.contexts import BASE_MOBILE_PORT
from orchard.hooks import build_hook_env, run_action, run_hook
from orchard.lifecycle import (
    archive_task,
    purge_active_task,
    purge_archived_task,
    resume_archived_task,
    revive_dead_task,
)
from orchard.monitors import (
    MON_STATUS_IDLE,
    MON_STATUS_PAUSED,
    PASTE_ENTER_DELAY_SECONDS,
    MonitorState,
    MonitorStore,
    monitor_tmux_session_name,
    run_monitor_once,
    set_monitor_mode,
    sync_persistent_monitors,
)
from orchard.notify import (
    _MAX_CLIPBOARD_BYTES,
    HostMemory,
    _age,
    _future_delta,
    _list_live_tmux_sessions,
    _write_attachment_bytes,
    notify_for_status,
    paste_into_tmux_pane,
    read_local_memory,
    read_remote_hosts_memory,
)
from orchard.previews import (
    PreviewStore,
    guess_content_type,
    render_directory_listing_html,
    render_preview_index_html,
    resolve_preview_target,
)
from orchard.reaper import poll_agent_activity, reap_all
from orchard.tasks import (
    STATUS_RUNNING,
    VALID_STATUSES,
    TaskRecord,
    TaskStore,
    sanitize_slug,
)
from orchard.worktree import WorktreeError, create_ephemeral_worktree, is_first_time_slot

TAILSCALE_CGNAT_NET = ipaddress.IPv4Network("100.64.0.0/10")
ASSETS_DIR = Path(__file__).resolve().parent / "mobile_assets"

ALLOWED_TMUX_KEYS = frozenset(
    {
        "Enter",
        "Escape",
        "Tab",
        "BTab",
        "BSpace",
        "Space",
        "Up",
        "Down",
        "Left",
        "Right",
        "PPage",
        "NPage",
        "Home",
        "End",
        "DC",
        "C-c",
        "C-d",
        "C-l",
        "C-o",
        "C-z",
        "C-u",
        "C-a",
        "C-e",
        "C-w",
        "C-k",
        "C-r",
        "y",
        "n",
        "Y",
        "N",
        "1",
        "2",
        "3",
        "4",
        "5",
        "q",
    }
)

_IMAGE_EXT_BY_MAGIC: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff", "jpg"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
)
_ALLOWED_IMAGE_EXTS = frozenset({"png", "jpg", "jpeg", "webp", "gif"})
_MAX_REQUEST_BODY_BYTES = 36 * 1024 * 1024  # accommodates base64 of up to 25 MiB image
_MAX_JOB_LOG_LINES = 400
_MAX_RETAINED_JOBS = 20


class MobileServerError(RuntimeError):
    """Raised when the mobile server cannot resolve tailnet address or bind."""


@dataclass(frozen=True)
class TailnetInfo:
    ipv4: str
    dns_name: str = ""
    source: str = ""  # "tailscale-cli" | "interface-scan"


def is_tailscale_ipv4(addr: str) -> bool:
    """Return True if *addr* is an IPv4 address inside Tailscale's 100.64.0.0/10 range."""
    try:
        ip = ipaddress.IPv4Address(addr.strip())
    except ValueError:
        return False
    return ip in TAILSCALE_CGNAT_NET


def _find_tailscale_binary() -> str | None:
    found = shutil.which("tailscale")
    if found:
        return found
    for candidate in (
        "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
        "/opt/homebrew/bin/tailscale",
        "/usr/local/bin/tailscale",
    ):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _scan_interfaces_for_tailnet_ip() -> str:
    """Fallback: inspect local network interfaces for a 100.64.0.0/10 Tailscale IPv4 address."""
    preferred: list[str] = []
    fallback: list[str] = []

    if shutil.which("ip"):
        try:
            proc = subprocess.run(
                ["ip", "-4", "-o", "addr", "show"],
                text=True,
                capture_output=True,
                timeout=3,
            )
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    parts = line.split()
                    if len(parts) < 4:
                        continue
                    iface = parts[1]
                    for idx, tok in enumerate(parts):
                        if tok == "inet" and idx + 1 < len(parts):
                            ip = parts[idx + 1].split("/", 1)[0]
                            if is_tailscale_ipv4(ip):
                                if iface.startswith(("tailscale", "utun")):
                                    preferred.append(ip)
                                else:
                                    fallback.append(ip)
        except (OSError, subprocess.TimeoutExpired):
            pass

    if not preferred and not fallback and shutil.which("ifconfig"):
        try:
            proc = subprocess.run(
                ["ifconfig"],
                text=True,
                capture_output=True,
                timeout=3,
            )
            if proc.returncode == 0:
                current_iface = ""
                for line in proc.stdout.splitlines():
                    if line and not line[0].isspace():
                        current_iface = line.split(":", 1)[0].strip()
                    m = re.search(r"\binet\s+(\d+\.\d+\.\d+\.\d+)\b", line)
                    if m and is_tailscale_ipv4(m.group(1)):
                        if current_iface.startswith(("utun", "tailscale")):
                            preferred.append(m.group(1))
                        else:
                            fallback.append(m.group(1))
        except (OSError, subprocess.TimeoutExpired):
            pass

    if preferred:
        return preferred[0]
    if fallback:
        return fallback[0]
    return ""


def resolve_tailnet_info() -> TailnetInfo:
    """Auto-detect this host's Tailscale IPv4 address and optional MagicDNS hostname."""
    ts_bin = _find_tailscale_binary()
    if ts_bin:
        try:
            proc = subprocess.run(
                [ts_bin, "status", "--json"],
                text=True,
                capture_output=True,
                timeout=4,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                data = json.loads(proc.stdout)
                backend_state = str(data.get("BackendState", ""))
                self_node = data.get("Self") or {}
                ips = self_node.get("TailscaleIPs") or []
                ipv4 = next((str(ip) for ip in ips if is_tailscale_ipv4(str(ip))), "")
                dns_name = str(self_node.get("DNSName", "")).rstrip(".")
                if ipv4 and backend_state not in ("Stopped", "NeedsLogin", "NoState"):
                    return TailnetInfo(ipv4=ipv4, dns_name=dns_name, source="tailscale-cli")
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, ValueError):
            pass

        try:
            proc = subprocess.run(
                [ts_bin, "ip", "-4"],
                text=True,
                capture_output=True,
                timeout=4,
            )
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    ip = line.strip()
                    if is_tailscale_ipv4(ip):
                        return TailnetInfo(ipv4=ip, dns_name="", source="tailscale-cli")
        except (OSError, subprocess.TimeoutExpired):
            pass

    scanned = _scan_interfaces_for_tailnet_ip()
    if scanned:
        return TailnetInfo(ipv4=scanned, dns_name="", source="interface-scan")

    raise MobileServerError(
        "Could not detect an active Tailscale IPv4 address (100.64.0.0/10). "
        "Make sure Tailscale is running and connected, or pass `--host 127.0.0.1` to bind locally."
    )


def resolve_bind_target(host_spec: str) -> tuple[str, TailnetInfo | None]:
    """Resolve `--host` / `[mobile].host` into `(bind_ip, tailnet_info)`."""
    clean = host_spec.strip()
    if not clean or clean.lower() in ("tailscale", "tailnet"):
        info = resolve_tailnet_info()
        return info.ipv4, info

    # Best-effort enrich with TailnetInfo if the caller explicitly passed the tailnet IP.
    info: TailnetInfo | None = None
    if is_tailscale_ipv4(clean):
        try:
            detected = resolve_tailnet_info()
            if detected.ipv4 == clean:
                info = detected
        except MobileServerError:
            info = TailnetInfo(ipv4=clean, dns_name="", source="explicit")
    return clean, info


def _detect_image_ext(raw: bytes, filename: str) -> str:
    for magic, ext in _IMAGE_EXT_BY_MAGIC:
        if raw.startswith(magic):
            return ext
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "webp"
    suffix = Path(filename).suffix.lower().lstrip(".")
    if suffix == "jpeg":
        return "jpg"
    if suffix in _ALLOWED_IMAGE_EXTS:
        return suffix
    return ""


def _trim_pane_trailing_blanks(text: str) -> str:
    lines = [line.rstrip(" ") for line in text.splitlines()]
    while len(lines) > 1 and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines)


def _tmux_attached_clients(session: str) -> int:
    proc = subprocess.run(
        ["tmux", "display-message", "-p", "-t", session, "#{session_attached}"],
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        return 0
    try:
        return int(proc.stdout.strip() or "0")
    except ValueError:
        return 0


def capture_tmux_pane(session: str, *, history_lines: int = 300) -> dict[str, Any]:
    """Capture ANSI-colored pane contents + metadata from a live tmux session."""
    if not tmux_session_exists(session):
        return {
            "alive": False,
            "session": session,
            "content": "",
            "hash": "",
            "cols": 0,
            "rows": 0,
            "cursor_x": 0,
            "cursor_y": 0,
            "command": "",
            "in_mode": False,
            "attached_clients": 0,
        }

    lines = max(40, min(int(history_lines), 2000))
    meta_fmt = (
        "#{pane_width}\t#{pane_height}\t#{cursor_x}\t#{cursor_y}"
        "\t#{pane_current_command}\t#{pane_in_mode}\t#{session_attached}"
    )
    meta_proc = subprocess.run(
        ["tmux", "display-message", "-p", "-t", session, meta_fmt],
        text=True,
        capture_output=True,
    )
    cols = rows = cursor_x = cursor_y = attached_clients = 0
    command = ""
    in_mode = False
    if meta_proc.returncode == 0 and meta_proc.stdout.strip():
        parts = meta_proc.stdout.rstrip("\n").split("\t")
        if len(parts) >= 6:
            try:
                cols = int(parts[0])
                rows = int(parts[1])
                cursor_x = int(parts[2])
                cursor_y = int(parts[3])
            except ValueError:
                pass
            command = parts[4]
            in_mode = parts[5] == "1"
            if len(parts) >= 7:
                try:
                    attached_clients = int(parts[6])
                except ValueError:
                    pass

    # `-J` joins soft-wrapped lines back into natural paragraphs so mobile wrapping flows cleanly.
    cap_proc = subprocess.run(
        ["tmux", "capture-pane", "-t", session, "-e", "-p", "-J", "-S", f"-{lines}"],
        text=True,
        capture_output=True,
    )
    if cap_proc.returncode != 0:
        return {
            "alive": False,
            "session": session,
            "content": "",
            "hash": "",
            "cols": cols,
            "rows": rows,
            "cursor_x": cursor_x,
            "cursor_y": cursor_y,
            "command": command,
            "in_mode": in_mode,
            "attached_clients": attached_clients,
        }

    content = _trim_pane_trailing_blanks(cap_proc.stdout)
    digest = hashlib.sha256(
        f"{cols}:{rows}:{cursor_x}:{cursor_y}:{command}:{in_mode}:{attached_clients}\n{content}".encode(
            "utf-8", errors="replace"
        )
    ).hexdigest()[:16]
    return {
        "alive": True,
        "session": session,
        "content": content,
        "hash": digest,
        "cols": cols,
        "rows": rows,
        "cursor_x": cursor_x,
        "cursor_y": cursor_y,
        "command": command,
        "in_mode": in_mode,
        "attached_clients": attached_clients,
    }


_SESSION_INPUT_LOCKS_GUARD = threading.Lock()
_SESSION_INPUT_LOCKS: dict[str, threading.Lock] = {}


def _session_input_lock(session: str) -> threading.Lock:
    with _SESSION_INPUT_LOCKS_GUARD:
        lock = _SESSION_INPUT_LOCKS.get(session)
        if lock is None:
            lock = threading.Lock()
            _SESSION_INPUT_LOCKS[session] = lock
        return lock


def send_tmux_keys(session: str, keys: list[str]) -> None:
    if not keys:
        raise ValueError("No keys specified.")
    for key in keys:
        if key not in ALLOWED_TMUX_KEYS:
            raise ValueError(f"Unsupported tmux key {key!r}")
    with _session_input_lock(session):
        if not tmux_session_exists(session):
            raise AgentError(f"tmux session {session!r} is not running")
        for key in keys:
            proc = subprocess.run(
                ["tmux", "send-keys", "-t", session, key],
                text=True,
                capture_output=True,
            )
            if proc.returncode != 0:
                raise AgentError(
                    f"tmux send-keys {key!r} failed: {proc.stderr.strip() or proc.returncode}"
                )


def send_tmux_text(
    session: str,
    text: str,
    *,
    enter: bool = True,
    literal: bool = False,
) -> None:
    with _session_input_lock(session):
        if not tmux_session_exists(session):
            raise AgentError(f"tmux session {session!r} is not running")
        if text:
            if literal:
                proc = subprocess.run(
                    ["tmux", "send-keys", "-l", "-t", session, "--", text],
                    text=True,
                    capture_output=True,
                )
                if proc.returncode != 0:
                    raise AgentError(
                        f"tmux send-keys literal failed: {proc.stderr.strip() or proc.returncode}"
                    )
            else:
                paste_into_tmux_pane(session, text)
        if enter:
            if text and PASTE_ENTER_DELAY_SECONDS > 0:
                time.sleep(PASTE_ENTER_DELAY_SECONDS)
            proc = subprocess.run(
                ["tmux", "send-keys", "-t", session, "Enter"],
                text=True,
                capture_output=True,
            )
            if proc.returncode != 0:
                raise AgentError(f"tmux Enter failed: {proc.stderr.strip() or proc.returncode}")


def resize_tmux_window(
    session: str,
    cols: int,
    rows: int,
    *,
    only_if_detached: bool = False,
) -> dict[str, Any]:
    if not tmux_session_exists(session):
        raise AgentError(f"tmux session {session!r} is not running")
    attached = _tmux_attached_clients(session)
    if only_if_detached and attached > 0:
        return {"resized": False, "attached_clients": attached}
    c = max(36, min(int(cols), 300))
    r = max(12, min(int(rows), 120))
    proc = subprocess.run(
        ["tmux", "resize-window", "-t", session, "-x", str(c), "-y", str(r)],
        text=True,
        capture_output=True,
        check=False,
    )
    # Restore `window-size latest` immediately so a later desktop `orchard attach` snaps back
    # to full desktop width while keeping the pane at the requested mobile size until then.
    subprocess.run(
        ["tmux", "set-option", "-w", "-t", session, "window-size", "latest"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return {
        "resized": proc.returncode == 0,
        "cols": c,
        "rows": r,
        "attached_clients": attached,
    }


@dataclass
class MobileJob:
    id: str
    kind: str  # e.g. "action"
    slug: str
    title: str
    status: str = "running"  # "running" | "succeeded" | "failed" | "cancelled"
    started_at: float = field(default_factory=time.time)
    finished_at: float = 0.0
    exit_code: int | None = None
    output_lines: deque[str] = field(default_factory=lambda: deque(maxlen=_MAX_JOB_LOG_LINES))
    proc: subprocess.Popen[str] | None = None

    def to_dict(self, *, include_output: bool = False) -> dict[str, Any]:
        tail_lines = list(self.output_lines)
        data: dict[str, Any] = {
            "id": self.id,
            "kind": self.kind,
            "slug": self.slug,
            "title": self.title,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "exit_code": self.exit_code,
            "output_tail": "\n".join(tail_lines[-6:]),
        }
        if include_output:
            data["output"] = "\n".join(tail_lines)
        return data


class MobileStateHub:
    """Shared state poller and action dispatcher backing the mobile HTTP/SSE API."""

    def __init__(
        self,
        config: OrchardConfig,
        *,
        refresh_seconds: float = 2.0,
        include_remote: bool = True,
        tailnet_info: TailnetInfo | None = None,
    ) -> None:
        self.config = config
        self.refresh_seconds = max(0.5, float(refresh_seconds))
        self.include_remote = include_remote
        self.tailnet_info = tailnet_info
        self.store = TaskStore(config)
        self.mon_store = MonitorStore(config)
        self.broker = PoolBroker(config)

        self._cond = threading.Condition()
        self._stop_event = threading.Event()
        self._force_refresh_event = threading.Event()
        self._poller_thread: threading.Thread | None = None
        self._terminal_events: dict[str, threading.Event] = {}
        self._terminal_events_lock = threading.Lock()

        self._local_mem: HostMemory = read_local_memory()
        self._remote_mems: list[HostMemory] = []
        self._tasks: list[TaskRecord] = self.store.list_all()
        self._archived: list[TaskRecord] = self.store.list_archived()
        self._monitors: list[tuple[MonitorConfig, MonitorState]] = self._load_monitors()
        self._live_sessions: set[str] = _list_live_tmux_sessions()
        self._pool_status: dict[str, Any] = self.broker.status()
        self._pending_removals: set[str] = set()
        self._jobs: dict[str, MobileJob] = {}
        self._job_order: deque[str] = deque(maxlen=_MAX_RETAINED_JOBS)
        self._toast: str = ""
        self._toast_seq: int = 0
        self._version: int = 1

    def _load_monitors(self) -> list[tuple[MonitorConfig, MonitorState]]:
        return [(mon, self.mon_store.get(name)) for name, mon in self.config.monitors.items()]

    def start(self) -> None:
        if self._poller_thread is not None and self._poller_thread.is_alive():
            return
        self._stop_event.clear()
        self._poller_thread = threading.Thread(
            target=self._bg_poller,
            name="orchard-mobile-poller",
            daemon=True,
        )
        self._poller_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._force_refresh_event.set()
        with self._cond:
            self._cond.notify_all()
        with self._terminal_events_lock:
            for ev in self._terminal_events.values():
                ev.set()

    @property
    def is_stopped(self) -> bool:
        return self._stop_event.is_set()

    def _bg_poller(self) -> None:
        last_remote = 0.0
        remote_mems: list[HostMemory] = []
        while not self._stop_event.is_set():
            try:
                now = time.time()
                for newly_idle in poll_agent_activity(self.config, now=now):
                    notify_for_status(newly_idle)
                sync_persistent_monitors(self.config, now=now)
                local_mem = read_local_memory()
                if self.include_remote and (now - last_remote >= 15.0 or not remote_mems):
                    remote_mems = read_remote_hosts_memory(self.config)
                    last_remote = now
                new_tasks = self.store.list_all()
                new_archived = self.store.list_archived()
                new_monitors = self._load_monitors()
                live_sessions = _list_live_tmux_sessions()
                pool_status = self.broker.status()
                with self._cond:
                    self._local_mem = local_mem
                    self._remote_mems = remote_mems
                    self._tasks = new_tasks
                    self._archived = new_archived
                    self._monitors = new_monitors
                    self._live_sessions = live_sessions
                    self._pool_status = pool_status
                    self._version += 1
                    self._cond.notify_all()
            except Exception:
                pass
            self._force_refresh_event.wait(timeout=self.refresh_seconds)
            self._force_refresh_event.clear()

    def sync_local(self, *, toast: str | None = None) -> None:
        new_tasks = self.store.list_all()
        new_archived = self.store.list_archived()
        new_monitors = self._load_monitors()
        live_sessions = _list_live_tmux_sessions()
        pool_status = self.broker.status()
        with self._cond:
            self._tasks = new_tasks
            self._archived = new_archived
            self._monitors = new_monitors
            self._live_sessions = live_sessions
            self._pool_status = pool_status
            if toast is not None:
                self._toast = toast
                self._toast_seq += 1
            self._version += 1
            self._cond.notify_all()

    def set_toast(self, message: str) -> None:
        with self._cond:
            self._toast = message
            self._toast_seq += 1
            self._version += 1
            self._cond.notify_all()

    def wait_for_version(self, seen_version: int, timeout: float = 15.0) -> int:
        with self._cond:
            if self._version == seen_version and not self._stop_event.is_set():
                self._cond.wait(timeout=timeout)
            return self._version

    def terminal_event(self, session: str) -> threading.Event:
        with self._terminal_events_lock:
            ev = self._terminal_events.get(session)
            if ev is None:
                ev = threading.Event()
                self._terminal_events[session] = ev
            return ev

    def notify_terminal(self, session: str) -> None:
        with self._terminal_events_lock:
            ev = self._terminal_events.get(session)
            if ev is not None:
                ev.set()

    def allowed_tmux_sessions(self) -> set[str]:
        allowed: set[str] = set()
        for t in self.store.list_all():
            if t.tmux_session:
                allowed.add(t.tmux_session)
        for name in self.config.monitors:
            allowed.add(monitor_tmux_session_name(self.config, name))
            st = self.mon_store.get(name)
            if st.persistent_session:
                allowed.add(st.persistent_session)
            if st.active_task_slug:
                t = self.store.get(st.active_task_slug)
                if t and t.tmux_session:
                    allowed.add(t.tmux_session)
        return allowed

    def task_for_session(self, session: str) -> TaskRecord | None:
        for t in self.store.list_all():
            if t.tmux_session == session:
                return t
        return None

    def snapshot(self) -> dict[str, Any]:
        now = time.time()
        with self._cond:
            local_mem = self._local_mem
            remote_mems = list(self._remote_mems)
            tasks = list(self._tasks)
            archived = list(self._archived)
            monitors = list(self._monitors)
            live_sessions = set(self._live_sessions)
            pool_status = self._pool_status
            pending = set(self._pending_removals)
            jobs = [
                self._jobs[jid].to_dict()
                for jid in reversed(self._job_order)
                if jid in self._jobs
            ]
            toast = self._toast
            toast_seq = self._toast_seq
            version = self._version

        slots_raw: dict[str, Lease | None] = pool_status.get("slots", {})
        pools_map: dict[str, list[str]] = pool_status.get("pools", {})
        waiters_raw = pool_status.get("waiters", [])

        slot_to_pools: dict[str, list[str]] = {}
        for pool_name, pool_slots in pools_map.items():
            for s in pool_slots:
                slot_to_pools.setdefault(s, []).append(pool_name)

        slots_out: list[dict[str, Any]] = []
        for slot_name, lease in slots_raw.items():
            if lease is None:
                slots_out.append(
                    {
                        "slot": slot_name,
                        "pools": slot_to_pools.get(slot_name, []),
                        "state": "free",
                        "pool": "",
                        "holder": "",
                        "priority": "",
                        "ttl_left": "",
                        "note": "",
                    }
                )
            else:
                left = max(0, int(lease.expires_at - now))
                slots_out.append(
                    {
                        "slot": slot_name,
                        "pools": slot_to_pools.get(slot_name, []),
                        "state": "held",
                        "pool": lease.pool,
                        "holder": lease.holder,
                        "priority": lease.priority,
                        "ttl_left": f"{left // 60}m{left % 60:02d}s",
                        "note": lease.note,
                    }
                )

        waiters_out = [
            {
                "position": idx,
                "pool": w.pool,
                "priority": w.priority,
                "holder": w.holder,
                "age": _age(w.created_at, now),
            }
            for idx, w in enumerate(waiters_raw, 1)
        ]

        memory_out: list[dict[str, Any]] = []
        for m in [local_mem, *remote_mems]:
            warn_gib = 30.0
            crit_gib = 15.0
            if m.disk_total_gib <= 0:
                disk_level = "unknown"
            elif m.disk_avail_gib < crit_gib:
                disk_level = "crit"
            elif m.disk_avail_gib < warn_gib:
                disk_level = "warn"
            else:
                disk_level = "ok"
            memory_out.append(
                {
                    "host": m.host,
                    "total_gib": round(m.total_gib, 1),
                    "used_gib": round(m.used_gib, 1),
                    "available_gib": round(m.available_gib, 1),
                    "swap_used_gib": round(m.swap_used_gib, 1),
                    "disk_total_gib": round(m.disk_total_gib, 0),
                    "disk_avail_gib": round(m.disk_avail_gib, 0),
                    "disk_level": disk_level,
                    "error": m.error,
                }
            )

        tasks_out = [
            {
                "slug": t.slug,
                "repo": t.repo,
                "agent": t.agent,
                "branch": t.branch,
                "worktree": t.worktree,
                "tmux_session": t.tmux_session,
                "status": t.status,
                "needs_attention": t.needs_attention,
                "message": t.message,
                "prompt": t.prompt,
                "summary": (t.message or t.prompt).replace("\n", " ").strip(),
                "tmux_alive": t.tmux_session in live_sessions,
                "created_at": t.created_at,
                "updated_at": t.updated_at,
                "age": _age(t.updated_at, now),
                "removing": t.slug in pending,
            }
            for t in tasks
            if t.slug not in pending
        ]

        archived_out = [
            {
                "slug": t.slug,
                "repo": t.repo,
                "agent": t.agent,
                "branch": t.branch,
                "prompt": t.prompt,
                "message": t.message,
                "summary": (t.message or t.prompt).replace("\n", " ").strip(),
                "archived_at": t.archived_at or t.updated_at,
                "age": _age(t.archived_at or t.updated_at, now),
            }
            for t in archived
        ]

        task_by_slug = {t.slug: t for t in tasks}
        monitors_out: list[dict[str, Any]] = []
        for mon, st in monitors:
            eff_mode = st.effective_mode(mon)
            state_val = MON_STATUS_PAUSED if st.paused else st.status
            linked_session = ""
            linked_alive = False
            linked_label = "—"
            if st.active_task_slug:
                linked_label = st.active_task_slug
                linked_task = task_by_slug.get(st.active_task_slug)
                if linked_task is not None:
                    linked_session = linked_task.tmux_session
                    linked_alive = linked_session in live_sessions
            elif st.persistent_session:
                linked_session = st.persistent_session
                linked_alive = linked_session in live_sessions
                linked_label = f"{linked_session} ({'up' if linked_alive else 'down'})"

            summary = st.last_summary or st.last_outcome or "(not run yet)"
            if st.last_outcome and st.last_outcome not in summary:
                summary = f"{summary} | last: {st.last_outcome}"
            monitors_out.append(
                {
                    "name": mon.name,
                    "schedule": mon.schedule,
                    "action": mon.action,
                    "repo": mon.repo,
                    "mode": eff_mode,
                    "status": state_val,
                    "paused": st.paused,
                    "last_run_at": st.last_run_at,
                    "last_age": _age(st.last_run_at, now) if st.last_run_at > 0 else "never",
                    "next_run_at": st.next_run_at,
                    "next_delta": "paused" if st.paused else _future_delta(st.next_run_at, now),
                    "active_task_slug": st.active_task_slug,
                    "persistent_session": st.persistent_session,
                    "linked_session": linked_session,
                    "linked_session_alive": linked_alive,
                    "linked_label": linked_label,
                    "summary": summary.replace("\n", " ").strip(),
                    "last_error": st.last_error,
                    "cooldown_active": st.cooldown_until > now,
                }
            )

        repos_list = self.config.repo_names()
        default_repo = self.config.defaults.repo or (repos_list[0] if repos_list else "")
        actions_out = [
            {
                "name": act.name,
                "label": act.label or act.name,
                "detach": act.detach,
                "pool": act.pool,
            }
            for act in self.config.actions.values()
        ]

        return {
            "version": version,
            "now": now,
            "context": self.config.context,
            "hostname": socket.gethostname(),
            "tailnet": (
                {"ipv4": self.tailnet_info.ipv4, "dns_name": self.tailnet_info.dns_name}
                if self.tailnet_info
                else None
            ),
            "config": {
                "context": self.config.context,
                "repos": repos_list,
                "default_repo": default_repo,
                "agents": list(supported_agents(self.config)),
                "default_agent": self.config.defaults.agent,
                "actions": actions_out,
                "valid_statuses": list(VALID_STATUSES),
                "peers": [
                    {"name": p.name, "ssh_host": p.ssh_host} for p in self.config.known_peers()
                ],
            },
            "actions": actions_out,
            "memory": memory_out,
            "tasks": tasks_out,
            "archived": archived_out,
            "monitors": monitors_out,
            "pools": {"slots": slots_out, "waiters": waiters_out},
            "jobs": jobs,
            "toast": toast,
            "toast_seq": toast_seq,
        }

    # --- Actions ---

    def spawn_task(
        self,
        *,
        raw_slug: str,
        prompt: str,
        repo: str | None = None,
        agent: str | None = None,
        base_ref: str | None = None,
        fetch: bool = False,
    ) -> dict[str, Any]:
        slug = sanitize_slug(raw_slug)
        if self.store.get(slug) is not None:
            raise ValueError(f"Task {slug!r} already exists.")
        repo_name = (repo or "").strip().lower()
        if not repo_name:
            try:
                repo_name = self.config.default_repo_name()
            except KeyError as exc:
                raise ValueError(str(exc)) from exc
        if repo_name not in self.config.repo_names():
            known = ", ".join(self.config.repo_names()) or "(none)"
            raise ValueError(f"Unknown repo {repo_name!r}. Choose from: {known}")
        agent_name = (agent or self.config.defaults.agent).strip().lower()
        if agent_name not in supported_agents(self.config):
            raise ValueError(f"Unsupported agent {agent_name!r}.")

        wt_path, branch = create_ephemeral_worktree(
            self.config,
            slug,
            repo=repo_name,
            base_ref=base_ref or None,
            fetch=bool(fetch),
        )
        from orchard.transfer import lookup_prior_conversation_id

        prior_cid = lookup_prior_conversation_id(agent_name, wt_path)
        first_time = agent_name == "agy" and is_first_time_slot(self.config, wt_path)
        session = spawn_agent_tmux(
            self.config,
            slug=slug,
            agent=agent_name,
            branch=branch,
            worktree=wt_path,
            repo=repo_name,
            prompt=prompt.strip(),
        )
        task = TaskRecord(
            slug=slug,
            agent=agent_name,
            branch=branch,
            worktree=str(wt_path),
            tmux_session=session,
            prompt=prompt.strip(),
            repo=repo_name,
            status=STATUS_RUNNING,
            prior_conversation_id=prior_cid,
        )
        self.store.save(task)
        run_hook(
            self.config,
            "on_spawn",
            slug=task.slug,
            repo=task.repo,
            branch=task.branch,
            worktree=wt_path,
            status=task.status,
        )
        msg = f"Spawned {slug} ({agent_name}) in {wt_path.name}"
        if first_time:
            msg += " — open terminal to confirm trust prompt if asked."
        self.sync_local(toast=msg)
        return {
            "ok": True,
            "slug": slug,
            "session": session,
            "first_time_slot": first_time,
            "message": msg,
        }

    def attach_task(self, slug: str) -> dict[str, Any]:
        task = self.store.get(slug)
        if task is None:
            raise KeyError(f"Unknown task {slug!r}")
        revived = False
        if not tmux_session_exists(task.tmux_session):
            task = revive_dead_task(self.config, self.store, task)
            revived = True
            self.sync_local(toast=f"Revived {task.slug} ({task.agent}).")
        return {
            "ok": True,
            "slug": task.slug,
            "session": task.tmux_session,
            "revived": revived,
            "agent": task.agent,
            "status": task.status,
        }

    def update_task_status(self, slug: str, status: str, message: str = "") -> dict[str, Any]:
        task = self.store.update_status(slug, status, message)
        self.sync_local(toast=f"Updated {task.slug} -> {task.status}.")
        return {"ok": True, "slug": task.slug, "status": task.status, "message": task.message}

    def start_task_action(self, slug: str, action_name: str) -> dict[str, Any]:
        task = self.store.get(slug)
        if task is None:
            raise KeyError(f"Unknown task {slug!r}")
        clean_name = action_name.strip()
        if not clean_name:
            raise ValueError("Action name is required.")
        action = self.config.actions.get(clean_name)
        if action is None:
            known = ", ".join(sorted(self.config.actions)) or "(none)"
            raise KeyError(f"Unknown action {clean_name!r}. Configured actions: {known}")

        label = action.label or action.name
        if action.detach:
            run_action(
                self.config,
                action,
                slug=task.slug,
                repo=task.repo,
                branch=task.branch,
                worktree=task.worktree,
            )
            msg = f"Launched {label} for {task.slug}."
            self.sync_local(toast=msg)
            return {"ok": True, "detached": True, "action": action.name, "message": msg}

        job_id = f"action-{action.name}-{task.slug}-{int(time.time() * 1000)}"
        job = MobileJob(
            id=job_id,
            kind="action",
            slug=task.slug,
            title=f"{label} ({task.slug})",
        )
        with self._cond:
            self._jobs[job_id] = job
            self._job_order.append(job_id)
            while len(self._jobs) > _MAX_RETAINED_JOBS:
                oldest = next(iter(self._jobs))
                if oldest not in self._job_order:
                    self._jobs.pop(oldest, None)
                else:
                    break
            self._toast = f"Started {label} for {task.slug}…"
            self._toast_seq += 1
            self._version += 1
            self._cond.notify_all()

        def _worker() -> None:
            cwd: str | None = None
            wt = Path(task.worktree)
            if task.worktree and wt.is_dir():
                cwd = str(wt)
            elif task.repo and task.repo in self.config.repos:
                rp = self.config.repos[task.repo].path
                if rp.is_dir():
                    cwd = str(rp)

            env = build_hook_env(
                self.config,
                slug=task.slug,
                repo=task.repo,
                branch=task.branch,
                worktree=task.worktree,
            )

            if action.pool:
                full_cmd = [
                    sys.executable,
                    "-m",
                    "orchard.cli",
                    "--config",
                    str(self.config.config_path),
                    "run",
                    "--pool",
                    action.pool,
                    "--priority",
                    URGENT,
                    "--task",
                    task.slug,
                    "--holder",
                    f"action:{action.name}:{task.slug}",
                    "--",
                    "bash",
                    "-lc",
                    action.command,
                ]
            else:
                full_cmd = ["bash", "-lc", action.command]

            try:
                proc = subprocess.Popen(
                    full_cmd,
                    cwd=cwd,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                )
                job.proc = proc
                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    line = raw_line.rstrip("\r\n")
                    with self._cond:
                        job.output_lines.append(line)
                        self._version += 1
                        self._cond.notify_all()
                rc = proc.wait()
                with self._cond:
                    job.exit_code = rc
                    job.finished_at = time.time()
                    if job.status != "cancelled":
                        job.status = "succeeded" if rc == 0 else "failed"
                    self._toast = f"{label} ({task.slug}) exited with code {rc}."
                    self._toast_seq += 1
                    self._version += 1
                    self._cond.notify_all()
            except Exception as exc:
                with self._cond:
                    job.output_lines.append(f"Error: {exc}")
                    job.status = "failed"
                    job.finished_at = time.time()
                    self._toast = f"{label} ({task.slug}) failed: {exc}"
                    self._toast_seq += 1
                    self._version += 1
                    self._cond.notify_all()
            finally:
                job.proc = None
                self.sync_local()

        threading.Thread(target=_worker, name=f"orchard-mobile-{job_id}", daemon=True).start()
        return {
            "ok": True,
            "detached": False,
            "action": action.name,
            "job": job.to_dict(include_output=True),
        }

    def start_async_remove(
        self,
        slug: str,
        *,
        force: bool = False,
        purge: bool = False,
    ) -> dict[str, Any]:
        task = self.store.get(slug)
        if task is None:
            raise KeyError(f"Unknown task {slug!r}")
        verb = "Purging" if purge else "Archiving"
        with self._cond:
            self._pending_removals.add(task.slug)
            self._toast = f"{verb} {task.slug}…"
            self._toast_seq += 1
            self._version += 1
            self._cond.notify_all()

        def _worker() -> None:
            try:
                if purge:
                    purge_active_task(self.config, self.store, self.broker, task, force=True)
                    result_msg = f"Purged task {task.slug} permanently."
                else:
                    _, saved_wip = archive_task(
                        self.config, self.store, self.broker, task, force=force
                    )
                    wip_note = " (WIP saved)" if saved_wip else ""
                    result_msg = f"Archived {task.slug}{wip_note}."
            except (WorktreeError, AgentError, BrokerError, OSError) as exc:
                result_msg = f"Archive failed (try force-archive): {exc}"
            finally:
                with self._cond:
                    self._pending_removals.discard(task.slug)
            self.sync_local(toast=result_msg)

        threading.Thread(
            target=_worker, name=f"orchard-mobile-rm-{task.slug}", daemon=True
        ).start()
        return {"ok": True, "message": f"{verb} {task.slug}…"}

    def resume_archived(self, slug: str) -> dict[str, Any]:
        resumed, restored_wip = resume_archived_task(self.config, self.store, slug)
        wip_note = " (WIP restored)" if restored_wip else ""
        msg = f"Resumed {resumed.slug}{wip_note}."
        self.sync_local(toast=msg)
        return {
            "ok": True,
            "slug": resumed.slug,
            "session": resumed.tmux_session,
            "restored_wip": restored_wip,
            "message": msg,
        }

    def purge_archived(self, slug: str) -> dict[str, Any]:
        archived = self.store.get_archived(slug)
        if archived is None:
            raise KeyError(f"No archived task {slug!r}")
        purge_archived_task(self.config, self.store, archived)
        msg = f"Purged archived task {archived.slug}."
        self.sync_local(toast=msg)
        return {"ok": True, "message": msg}

    def get_job(self, job_id: str) -> dict[str, Any]:
        with self._cond:
            job = self._jobs.get(job_id)
            if job is None:
                raise KeyError(f"Unknown job {job_id!r}")
            return job.to_dict(include_output=True)

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        with self._cond:
            job = self._jobs.get(job_id)
            if job is None:
                raise KeyError(f"Unknown job {job_id!r}")
            proc = job.proc
            if proc is not None and proc.poll() is None:
                job.status = "cancelled"
                try:
                    proc.send_signal(signal.SIGTERM)
                except OSError:
                    pass
                self._toast = f"Cancelling {job.title}…"
                self._toast_seq += 1
                self._version += 1
                self._cond.notify_all()
                return {"ok": True, "cancelled": True, "job": job.to_dict(include_output=True)}
            return {"ok": True, "cancelled": False, "job": job.to_dict(include_output=True)}

    def run_monitor_async(self, name: str) -> dict[str, Any]:
        if name not in self.config.monitors:
            raise KeyError(f"Unknown monitor {name!r}")
        mon = self.config.monitors[name]
        self.set_toast(f"Running monitor {mon.name}…")

        def _worker() -> None:
            try:
                st = run_monitor_once(self.config, mon)
                msg = f"Monitor {mon.name} -> {st.status}: {st.last_summary}"
            except Exception as exc:
                msg = f"Monitor {mon.name} failed: {exc}"
            self.sync_local(toast=msg)

        threading.Thread(
            target=_worker, name=f"orchard-mobile-mon-{mon.name}", daemon=True
        ).start()
        return {"ok": True, "message": f"Running monitor {mon.name}…"}

    def toggle_monitor_mode(self, name: str, mode: str | None = None) -> dict[str, Any]:
        if name not in self.config.monitors:
            raise KeyError(f"Unknown monitor {name!r}")
        mon = self.config.monitors[name]
        st = self.mon_store.get(name)
        if mode is None:
            cur = st.effective_mode(mon)
            next_mode = "active" if cur == "observe" else "observe"
        else:
            next_mode = mode.strip().lower()
        set_monitor_mode(self.mon_store, name, next_mode)
        msg = f"Monitor {name} mode -> {next_mode}."
        self.sync_local(toast=msg)
        return {"ok": True, "mode": next_mode, "message": msg}

    def toggle_monitor_pause(self, name: str, paused: bool | None = None) -> dict[str, Any]:
        if name not in self.config.monitors:
            raise KeyError(f"Unknown monitor {name!r}")
        st = self.mon_store.get(name)
        st.paused = (not st.paused) if paused is None else bool(paused)
        st.status = MON_STATUS_PAUSED if st.paused else MON_STATUS_IDLE
        self.mon_store.save(st)
        msg = f"{'Paused' if st.paused else 'Resumed'} {name}."
        self.sync_local(toast=msg)
        return {"ok": True, "paused": st.paused, "message": msg}

    def reset_monitor(self, name: str) -> dict[str, Any]:
        if name not in self.config.monitors:
            raise KeyError(f"Unknown monitor {name!r}")
        st = self.mon_store.get(name)
        st.cooldown_until = 0.0
        st.last_dedup_key = ""
        st.seen_ids = []
        st.spawn_timestamps = []
        self.mon_store.save(st)
        msg = f"Cleared cooldown & seen state for {name}."
        self.sync_local(toast=msg)
        return {"ok": True, "message": msg}

    def monitor_logs(self, name: str, *, lines: int = 40) -> dict[str, Any]:
        if name not in self.config.monitors:
            raise KeyError(f"Unknown monitor {name!r}")
        st = self.mon_store.get(name)
        tail = self.mon_store.tail_log(name, lines=max(1, min(lines, 200)))
        return {"ok": True, "name": name, "status": st.status, "logs": tail or "(no logs yet)"}

    def attach_monitor(self, name: str) -> dict[str, Any]:
        if name not in self.config.monitors:
            raise KeyError(f"Unknown monitor {name!r}")
        st = self.mon_store.get(name)
        if st.persistent_session and tmux_session_exists(st.persistent_session):
            return {"ok": True, "session": st.persistent_session, "label": name}
        if st.active_task_slug:
            task = self.store.get(st.active_task_slug)
            if task is not None:
                if not tmux_session_exists(task.tmux_session):
                    task = revive_dead_task(self.config, self.store, task)
                    self.sync_local(toast=f"Revived {task.slug} ({task.agent}).")
                return {"ok": True, "session": task.tmux_session, "label": task.slug}
        raise KeyError(f"No active session for monitor {name!r}.")

    def release_pool_slot(self, slot: str) -> dict[str, Any]:
        status = self.broker.status()
        if slot not in status["slots"]:
            raise KeyError(f"Unknown slot {slot!r}")
        if status["slots"][slot] is None:
            msg = f"Slot {slot!r} is already free."
            self.set_toast(msg)
            return {"ok": True, "released": False, "message": msg}
        self.broker.release(slot, force=True)
        msg = f"Force-released slot {slot}."
        self.sync_local(toast=msg)
        return {"ok": True, "released": True, "message": msg}

    def run_reap(self) -> dict[str, Any]:
        rep = reap_all(self.config)
        msg = (
            f"Reaped {len(rep.reaped_leases)} lease(s), "
            f"{len(rep.stopped_tasks)} dead task(s), "
            f"{len(rep.cleaned_monitor_tasks)} monitor task(s)."
        )
        self.sync_local(toast=msg)
        return {
            "ok": True,
            "reaped_leases": len(rep.reaped_leases),
            "stopped_tasks": len(rep.stopped_tasks),
            "cleaned_monitor_tasks": len(rep.cleaned_monitor_tasks),
            "message": msg,
        }

    def list_peer_tasks(self, peer: str) -> dict[str, Any]:
        from orchard.transfer import list_remote_tasks

        listing = list_remote_tasks(self.config, peer)
        return {
            "ok": True,
            "peer": peer,
            "active": list(listing.get("active", [])),
            "archived": list(listing.get("archived", []))[:20],
        }

    def transfer_push_async(
        self,
        slug: str,
        *,
        peer: str,
        target_agent: str | None = None,
        force_stop: bool = False,
        force_replace: bool = False,
    ) -> dict[str, Any]:
        if self.store.get(slug) is None and self.store.get_archived(slug) is None:
            raise KeyError(f"Unknown task {slug!r}")
        clean_peer = peer.strip()
        if not clean_peer:
            raise ValueError("Destination peer is required.")
        self.config.resolve_peer(clean_peer)
        start_msg = f"Transferring {slug} -> {clean_peer}…"
        self.set_toast(start_msg)

        def _worker() -> None:
            from orchard.transfer import TransferError, push_task_to_peer

            try:
                res = push_task_to_peer(
                    self.config,
                    slug,
                    clean_peer,
                    target_agent=target_agent or None,
                    force_stop=force_stop,
                    force_replace=force_replace,
                )
                msg = f"Transferred {res.target_slug} -> {res.peer} ({res.conversation_mode})."
            except (TransferError, WorktreeError, AgentError, ValueError, KeyError) as exc:
                msg = f"Transfer failed: {exc}"
            self.sync_local(toast=msg)

        threading.Thread(
            target=_worker, name=f"orchard-mobile-push-{slug}", daemon=True
        ).start()
        return {"ok": True, "message": start_msg}

    def transfer_pull_async(
        self,
        *,
        peer: str,
        slug: str,
        target_agent: str | None = None,
        force_stop: bool = False,
        force_replace: bool = False,
    ) -> dict[str, Any]:
        clean_peer = peer.strip()
        clean_slug = slug.strip()
        if not clean_peer or not clean_slug:
            raise ValueError("Both source peer and task slug are required.")
        self.config.resolve_peer(clean_peer)
        start_msg = f"Pulling {clean_slug} <- {clean_peer}…"
        self.set_toast(start_msg)

        def _worker() -> None:
            from orchard.transfer import TransferError, pull_task_from_peer

            try:
                res = pull_task_from_peer(
                    self.config,
                    clean_slug,
                    clean_peer,
                    target_agent=target_agent or None,
                    force_stop=force_stop,
                    force_replace=force_replace,
                )
                msg = f"Pulled {res.target_slug} <- {res.peer} ({res.conversation_mode})."
            except (TransferError, WorktreeError, AgentError, ValueError, KeyError) as exc:
                msg = f"Pull failed: {exc}"
            self.sync_local(toast=msg)

        threading.Thread(
            target=_worker, name=f"orchard-mobile-pull-{clean_slug}", daemon=True
        ).start()
        return {"ok": True, "message": start_msg}

    def save_attachment(
        self,
        *,
        filename: str,
        data_base64: str,
        prefix: str = "mobile",
        session: str = "",
    ) -> dict[str, Any]:
        b64_clean = data_base64.strip()
        if b64_clean.startswith("data:") and "," in b64_clean:
            b64_clean = b64_clean.split(",", 1)[1]
        try:
            raw = base64.b64decode(b64_clean, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("Invalid base64 image payload.") from exc
        if not raw:
            raise ValueError("Empty attachment.")
        if len(raw) > _MAX_CLIPBOARD_BYTES:
            raise ValueError("Attachment exceeds 25 MiB limit.")
        ext = _detect_image_ext(raw, filename)
        if not ext:
            raise ValueError("Unsupported image format; use PNG, JPEG, GIF, or WebP.")
        safe_prefix = (
            re.sub(r"[^a-zA-Z0-9._-]+", "-", prefix.strip() or "mobile").strip("-.") or "mobile"
        )
        attachments_dir = self.config.paths.attachments_dir
        out_path = _write_attachment_bytes(raw, ext, attachments_dir, safe_prefix)

        pasted = False
        if session:
            if session not in self.allowed_tmux_sessions():
                raise PermissionError(f"Session {session!r} is not managed by orchard.")
            with _session_input_lock(session):
                paste_into_tmux_pane(session, f"{out_path} ")
            self.notify_terminal(session)
            pasted = True
        return {"ok": True, "path": str(out_path), "pasted": pasted}


def _read_asset(name: str) -> bytes:
    path = (ASSETS_DIR / name).resolve()
    if path.parent != ASSETS_DIR.resolve() or not path.is_file():
        raise FileNotFoundError(name)
    return path.read_bytes()


def _extract_host_header_name(host_header: str) -> str:
    """Parse hostname (without port or trailing dot) from an HTTP Host header."""
    raw = host_header.strip()
    if not raw or any(ch in raw for ch in ("/", "@", "?", "#", " ", "\t")):
        return ""
    try:
        parsed = urlparse(f"http://{raw}")
    except ValueError:
        return ""
    if not parsed.hostname:
        return ""
    return parsed.hostname.rstrip(".").lower()


class _PreviewRequestHandler(BaseHTTPRequestHandler):
    """Isolated HTTP handler that serves only `/preview/*` on a separate origin/port."""

    protocol_version = "HTTP/1.1"
    server: OrchardPreviewServer  # type: ignore[assignment]

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: ARG002
        return

    def _is_allowed_host(self, hostname: str) -> bool:
        clean = hostname.strip().rstrip(".").lower()
        if not clean:
            return False
        if clean in self.server.allowed_hosts:
            return True
        if is_tailscale_ipv4(clean) and clean == self.server.bind_host.lower():
            return True
        return False

    def _request_hostname(self) -> str:
        host_hdr = self.headers.get("Host", "").strip()
        if not host_hdr:
            return ""
        parsed = urlparse(f"http://{host_hdr}")
        return (parsed.hostname or "").rstrip(".").lower()

    def _check_host(self) -> bool:
        return self._is_allowed_host(self._request_hostname())

    def _is_authenticated(self) -> bool:
        token = self.server.auth_token
        if not token:
            return True
        auth_hdr = self.headers.get("Authorization", "").strip()
        if auth_hdr.startswith("Bearer "):
            candidate = auth_hdr[len("Bearer ") :].strip()
            if hmac.compare_digest(candidate, token):
                return True
        cookie_hdr = self.headers.get("Cookie", "")
        if cookie_hdr:
            jar = SimpleCookie()
            try:
                jar.load(cookie_hdr)
            except Exception:
                return False
            morsel = jar.get(self.server.config.preview_cookie_name)
            if morsel is not None and hmac.compare_digest(morsel.value, token):
                return True
        return False

    def _send_html(self, body_html: str, status: HTTPStatus = HTTPStatus.OK) -> None:
        raw = body_html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'",
        )
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _send_file(self, file_path: Path) -> None:
        try:
            stat = file_path.stat()
        except OSError:
            self._send_html("<h1>404 Not Found</h1>", HTTPStatus.NOT_FOUND)
            return
        content_type = guess_content_type(file_path)
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(stat.st_size))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            with open(file_path, "rb") as fh:
                while True:
                    chunk = fh.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_redirect(self, location: str, extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(HTTPStatus.FOUND)
        self.send_header("Location", location)
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        if not self._check_host():
            self._send_html("<h1>403 Forbidden</h1>", HTTPStatus.FORBIDDEN)
            return

        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path == "/":
            target = "/preview/"
            if parsed.query:
                target = f"{target}?{parsed.query}"
            self._send_redirect(target)
            return

        if not (path == "/preview" or path.startswith("/preview/")):
            self._send_html("<h1>404 Not Found</h1>", HTTPStatus.NOT_FOUND)
            return

        # Magic token login on the preview origin sets a preview-scoped cookie.
        if not path.startswith("//") and self.server.auth_token and "token" in qs:
            provided = (qs["token"][0] if qs["token"] else "").strip()
            if hmac.compare_digest(provided, self.server.auth_token):
                cookie = (
                    f"{self.server.config.preview_cookie_name}={self.server.auth_token}; "
                    "Path=/preview; HttpOnly; SameSite=Strict; Max-Age=2592000"
                )
                self._send_redirect(path, extra_headers={"Set-Cookie": cookie})
                return

        if self.server.auth_token and not self._is_authenticated():
            self._send_html(
                "<!doctype html><html><body style='font-family:sans-serif;padding:24px'>"
                "<h1>Authentication required</h1>"
                "<p>Open the tokenized URL printed by <code>orchard preview</code> to "
                "authenticate this browser.</p></body></html>",
                HTTPStatus.UNAUTHORIZED,
            )
            return

        if path == "/preview":
            self._send_redirect("/preview/")
            return

        store = PreviewStore(self.server.config)
        if path == "/preview/":
            req_host = self._request_hostname() or self.server.bind_host
            mobile_url = f"http://{req_host}:{self.server.mobile_port}/"
            self._send_html(
                render_preview_index_html(
                    store.list(),
                    mobile_url=mobile_url,
                    context=self.server.config.context,
                )
            )
            return

        rest = path[len("/preview/") :]
        if "/" not in rest:
            name = unquote(rest)
            record = store.get(name)
            if record is None:
                self._send_html(
                    f"<h1>404 Preview not found: {html.escape(name)}</h1>",
                    HTTPStatus.NOT_FOUND,
                )
                return
            self._send_redirect(record.url_path)
            return

        raw_name, rel_path = rest.split("/", 1)
        name = unquote(raw_name)
        record = store.get(name)
        if record is None:
            self._send_html(
                f"<h1>404 Preview not found: {html.escape(name)}</h1>",
                HTTPStatus.NOT_FOUND,
            )
            return

        try:
            target, is_dir = resolve_preview_target(record, rel_path)
        except PermissionError as exc:
            self._send_html(
                f"<h1>403 Forbidden</h1><p>{html.escape(str(exc))}</p>",
                HTTPStatus.FORBIDDEN,
            )
            return
        except FileNotFoundError:
            self._send_html("<h1>404 Not Found</h1>", HTTPStatus.NOT_FOUND)
            return

        if is_dir:
            if rel_path and not rel_path.endswith("/"):
                self._send_redirect(path + "/")
                return
            self._send_html(render_directory_listing_html(record, target, rel_path))
            return

        self._send_file(target)


class OrchardPreviewServer(ThreadingHTTPServer):
    """Dedicated preview HTTP server bound to a separate port/origin from the mobile API."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        config: OrchardConfig,
        *,
        allowed_hosts: frozenset[str],
        mobile_port: int,
        auth_token: str = "",
    ) -> None:
        self.config = config
        self.allowed_hosts = allowed_hosts
        self.mobile_port = mobile_port
        self.auth_token = auth_token
        self._thread: threading.Thread | None = None
        super().__init__(server_address, _PreviewRequestHandler)

    @property
    def bind_host(self) -> str:
        return str(self.server_address[0])

    @property
    def bind_port(self) -> int:
        return int(self.server_address[1])

    def start_background(self) -> threading.Thread:
        if self._thread is not None and self._thread.is_alive():
            return self._thread
        self._thread = threading.Thread(
            target=self.serve_forever,
            kwargs={"poll_interval": 0.25},
            name="orchard-preview-http",
            daemon=True,
        )
        self._thread.start()
        return self._thread


class OrchardMobileServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        hub: MobileStateHub,
        *,
        auth_token: str = "",
        preview_port: int | None = None,
    ) -> None:
        self.hub = hub
        self.auth_token = auth_token
        self._configured_host = str(server_address[0]).strip().rstrip(".")
        self.preview_server: OrchardPreviewServer | None = None
        super().__init__(server_address, _MobileRequestHandler)
        self.allowed_hosts = self._build_allowed_hosts()
        if preview_port is not None:
            try:
                self.preview_server = OrchardPreviewServer(
                    (self.bind_host, preview_port),
                    hub.config,
                    allowed_hosts=self.allowed_hosts,
                    mobile_port=self.bind_port,
                    auth_token=auth_token,
                )
            except OSError as exc:
                super().server_close()
                raise MobileServerError(
                    f"Failed to bind preview server on {self.bind_host}:{preview_port}: {exc}"
                ) from exc

    def _build_allowed_hosts(self) -> frozenset[str]:
        hosts: set[str] = set()
        for raw_host in (self._configured_host, self.bind_host):
            h = raw_host.rstrip(".").lower()
            if h in ("127.0.0.1", "::1", "localhost"):
                hosts.update({"127.0.0.1", "::1", "localhost"})
            elif h not in ("", "0.0.0.0", "::"):
                hosts.add(h)
        if self.bind_host.rstrip(".").lower() in ("", "0.0.0.0", "::"):
            hosts.update({"127.0.0.1", "::1", "localhost"})
            local_name = socket.gethostname().rstrip(".").lower()
            if local_name:
                hosts.add(local_name)
                hosts.add(local_name.split(".", 1)[0])
        info = self.hub.tailnet_info
        if info:
            if info.ipv4:
                hosts.add(info.ipv4.lower())
            if info.dns_name:
                fqdn = info.dns_name.rstrip(".").lower()
                hosts.add(fqdn)
                hosts.add(fqdn.split(".", 1)[0])
        return frozenset(hosts)

    @property
    def bind_host(self) -> str:
        return str(self.server_address[0])

    @property
    def bind_port(self) -> int:
        return int(self.server_address[1])

    @property
    def preview_port(self) -> int:
        if self.preview_server is not None:
            return self.preview_server.bind_port
        return 0

    def start_preview_server(self) -> None:
        if self.preview_server is not None:
            self.preview_server.start_background()

    def access_urls(self) -> list[str]:
        urls = [f"http://{self.bind_host}:{self.bind_port}"]
        if (
            self._configured_host
            and self._configured_host.lower() not in (self.bind_host.lower(), "0.0.0.0", "::")
        ):
            urls.append(f"http://{self._configured_host}:{self.bind_port}")
        info = self.hub.tailnet_info
        if info and info.dns_name and info.dns_name != self.bind_host:
            dns_url = f"http://{info.dns_name}:{self.bind_port}"
            if dns_url not in urls:
                urls.append(dns_url)
        return urls

    def shutdown(self) -> None:
        if self.preview_server is not None:
            self.preview_server.shutdown()
        self.hub.stop()
        super().shutdown()

    def server_close(self) -> None:
        if self.preview_server is not None:
            self.preview_server.server_close()
        super().server_close()


class _MobileRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: OrchardMobileServer

    def log_message(self, format: str, *args: Any) -> None:
        # Suppress noisy per-request stderr logging (especially when embedded inside `orchard tui`).
        return

    # --- Security & Auth ---

    def _is_authenticated(self) -> bool:
        expected = self.server.auth_token
        if not expected:
            return True
        auth_hdr = self.headers.get("Authorization", "")
        if auth_hdr.startswith("Bearer "):
            candidate = auth_hdr[7:].strip()
            if hmac.compare_digest(candidate, expected):
                return True
        cookie_hdr = self.headers.get("Cookie", "")
        if cookie_hdr:
            jar = SimpleCookie()
            try:
                jar.load(cookie_hdr)
            except Exception:
                jar = SimpleCookie()
            morsel = jar.get(self.server.hub.config.mobile_cookie_name)
            if morsel is not None and hmac.compare_digest(morsel.value, expected):
                return True
        return False

    def _is_allowed_host(self, hostname: str) -> bool:
        if not hostname:
            return False
        if hostname in self.server.allowed_hosts:
            return True
        if self.server.bind_host in ("0.0.0.0", "::"):
            try:
                ip = ipaddress.ip_address(hostname)
                return ip.is_private or ip.is_loopback or (
                    isinstance(ip, ipaddress.IPv4Address) and ip in TAILSCALE_CGNAT_NET
                )
            except ValueError:
                return False
        return False

    def _check_host(self) -> bool:
        host_hdr = self.headers.get("Host", "").strip()
        hostname = _extract_host_header_name(host_hdr)
        return self._is_allowed_host(hostname)

    def _check_origin(self) -> bool:
        if not self._check_host():
            return False
        sec_fetch_site = self.headers.get("Sec-Fetch-Site", "").strip().lower()
        if sec_fetch_site == "cross-site":
            return False
        origin = self.headers.get("Origin", "").strip()
        if origin:
            parsed = urlparse(origin)
            host_hdr = self.headers.get("Host", "").strip()
            origin_host = (parsed.hostname or "").rstrip(".").lower()
            if (
                parsed.scheme not in ("http", "https")
                or not host_hdr
                or parsed.netloc.lower() != host_hdr.lower()
                or not self._is_allowed_host(origin_host)
            ):
                return False
        return True

    def _require_csrf(self) -> bool:
        if not self._check_origin():
            self._send_json(
                {"ok": False, "error": "Cross-origin request blocked."},
                HTTPStatus.FORBIDDEN,
            )
            return False
        if self.headers.get("X-Orchard-Request", "").strip() != "1":
            self._send_json(
                {"ok": False, "error": "Missing required X-Orchard-Request header."},
                HTTPStatus.FORBIDDEN,
            )
            return False
        return True

    def _require_api_auth(self, *, mutating: bool = False) -> bool:
        if mutating and not self._require_csrf():
            return False
        if not mutating and not self._check_origin():
            self._send_json(
                {"ok": False, "error": "Cross-origin request blocked."},
                HTTPStatus.FORBIDDEN,
            )
            return False
        if not self._is_authenticated():
            self._send_json(
                {"ok": False, "error": "Authentication required."},
                HTTPStatus.UNAUTHORIZED,
            )
            return False
        return True

    # --- Response Helpers ---

    def _send_bytes(
        self,
        body: bytes,
        content_type: str,
        status: HTTPStatus = HTTPStatus.OK,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _send_json(
        self,
        payload: dict[str, Any],
        status: HTTPStatus = HTTPStatus.OK,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        raw = json.dumps(payload, separators=(",", ":")).encode()
        self._send_bytes(
            raw, "application/json; charset=utf-8", status, extra_headers=extra_headers
        )

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header.") from exc
        if length < 0 or length > _MAX_REQUEST_BODY_BYTES:
            raise ValueError("Request body too large.")
        if length == 0:
            return {}
        body = self.rfile.read(length)
        if not body:
            return {}
        try:
            parsed = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"Invalid JSON body: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("Expected JSON object body.")
        return parsed

    def _send_auth_cookie_header(self, token: str) -> dict[str, str]:
        cookie_name = self.server.hub.config.mobile_cookie_name
        return {
            "Set-Cookie": (
                f"{cookie_name}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age=2592000"
            )
        }

    # --- SSE Helpers ---

    def _begin_sse(self) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True

    def _write_sse_event(self, event: str, payload: dict[str, Any]) -> bool:
        data = json.dumps(payload, separators=(",", ":"))
        chunk = f"event: {event}\ndata: {data}\n\n".encode()
        try:
            self.wfile.write(chunk)
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, OSError):
            return False

    def _write_sse_keepalive(self) -> bool:
        try:
            self.wfile.write(b": keepalive\n\n")
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, OSError):
            return False

    # --- GET Routing ---

    def do_GET(self) -> None:  # noqa: N802
        if not self._check_host():
            self._send_json(
                {"ok": False, "error": "Invalid Host header."},
                HTTPStatus.FORBIDDEN,
            )
            return

        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        # Magic token login URL: `/?token=<secret>` sets HttpOnly cookie and redirects to `/`
        if path == "/" and self.server.auth_token and "token" in qs:
            provided = (qs["token"][0] if qs["token"] else "").strip()
            if hmac.compare_digest(provided, self.server.auth_token):
                self.send_response(HTTPStatus.FOUND)
                self.send_header("Location", "/")
                for k, v in self._send_auth_cookie_header(self.server.auth_token).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

        if (path == "/preview" or path.startswith("/preview/")) and self.server.preview_port:
            host_hdr = self.headers.get("Host", "").strip()
            req_host = (urlparse(f"http://{host_hdr}").hostname or self.server.bind_host).rstrip(
                "."
            )
            dest = f"http://{req_host}:{self.server.preview_port}{path}"
            if parsed.query:
                dest = f"{dest}?{parsed.query}"
            elif self.server.auth_token and self._is_authenticated():
                dest = f"{dest}?token={self.server.auth_token}"
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", dest)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if path == "/":
            self._serve_asset("index.html", "text/html; charset=utf-8")
            return
        if path == "/app.css":
            self._serve_asset("app.css", "text/css; charset=utf-8")
            return
        if path == "/app.js":
            self._serve_asset("app.js", "application/javascript; charset=utf-8")
            return
        if path == "/manifest.webmanifest":
            self._serve_asset("manifest.webmanifest", "application/manifest+json; charset=utf-8")
            return
        if path == "/icon.svg":
            self._serve_asset("icon.svg", "image/svg+xml; charset=utf-8")
            return

        if path == "/api/health":
            self._send_json(
                {
                    "ok": True,
                    "context": self.server.hub.config.context,
                    "auth_required": bool(self.server.auth_token),
                    "authenticated": self._is_authenticated(),
                }
            )
            return

        if not path.startswith("/api/"):
            self._send_json({"ok": False, "error": "Not found."}, HTTPStatus.NOT_FOUND)
            return

        if not self._require_api_auth(mutating=False):
            return

        try:
            if path == "/api/state":
                self._send_json(self.server.hub.snapshot())
                return

            if path == "/api/previews":
                records = PreviewStore(self.server.hub.config).list()
                self._send_json(
                    {
                        "ok": True,
                        "previews": [
                            {
                                **rec.to_dict(),
                                "url_path": rec.url_path,
                                "exists": rec.root_exists(),
                            }
                            for rec in records
                        ],
                    }
                )
                return

            if path == "/api/events":
                self._handle_state_sse()
                return

            if path == "/api/terminal/snapshot":
                session = (qs.get("session", [""])[0] or "").strip()
                lines = int(qs.get("lines", ["300"])[0] or "300")
                self._handle_terminal_snapshot(session, lines)
                return

            if path == "/api/terminal/stream":
                session = (qs.get("session", [""])[0] or "").strip()
                lines = int(qs.get("lines", ["300"])[0] or "300")
                self._handle_terminal_sse(session, lines)
                return

            m_logs = re.fullmatch(r"/api/monitors/([^/]+)/logs", path)
            if m_logs:
                name = unquote(m_logs.group(1))
                lines = int(qs.get("lines", ["40"])[0] or "40")
                self._send_json(self.server.hub.monitor_logs(name, lines=lines))
                return

            m_job = re.fullmatch(r"/api/jobs/([^/]+)", path)
            if m_job:
                job_id = unquote(m_job.group(1))
                self._send_json({"ok": True, "job": self.server.hub.get_job(job_id)})
                return

            m_peer_tasks = re.fullmatch(r"/api/transfer/peers/([^/]+)/tasks", path)
            if m_peer_tasks:
                peer_name = unquote(m_peer_tasks.group(1))
                self._send_json(self.server.hub.list_peer_tasks(peer_name))
                return

            self._send_json({"ok": False, "error": "Not found."}, HTTPStatus.NOT_FOUND)
        except KeyError as exc:
            self._send_json({"ok": False, "error": str(exc).strip("'")}, HTTPStatus.NOT_FOUND)
        except PermissionError as exc:
            self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.FORBIDDEN)
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def _serve_asset(self, filename: str, content_type: str) -> None:
        try:
            data = _read_asset(filename)
        except FileNotFoundError:
            self._send_json({"ok": False, "error": "Asset not found."}, HTTPStatus.NOT_FOUND)
            return
        self._send_bytes(data, content_type)

    def _handle_state_sse(self) -> None:
        hub = self.server.hub
        self._begin_sse()
        snap = hub.snapshot()
        last_ver = int(snap["version"])
        if not self._write_sse_event("state", snap):
            return
        while not hub.is_stopped:
            new_ver = hub.wait_for_version(last_ver, timeout=15.0)
            if hub.is_stopped:
                break
            if new_ver != last_ver:
                snap = hub.snapshot()
                last_ver = int(snap["version"])
                if not self._write_sse_event("state", snap):
                    break
            else:
                if not self._write_sse_keepalive():
                    break

    def _handle_terminal_snapshot(self, session: str, lines: int) -> None:
        if not session:
            raise ValueError("Missing session parameter.")
        hub = self.server.hub
        if session not in hub.allowed_tmux_sessions():
            raise PermissionError(f"Session {session!r} is not managed by orchard.")
        frame = capture_tmux_pane(session, history_lines=lines)
        task = hub.task_for_session(session)
        frame["task"] = (
            {
                "slug": task.slug,
                "agent": task.agent,
                "repo": task.repo,
                "status": task.status,
                "message": task.message,
            }
            if task is not None
            else None
        )
        self._send_json({"ok": True, **frame})

    def _handle_terminal_sse(self, session: str, lines: int) -> None:
        if not session:
            raise ValueError("Missing session parameter.")
        hub = self.server.hub
        if session not in hub.allowed_tmux_sessions():
            raise PermissionError(f"Session {session!r} is not managed by orchard.")

        self._begin_sse()
        ev = hub.terminal_event(session)
        last_hash: str | None = None
        last_alive: bool | None = None
        last_ping = time.monotonic()

        while not hub.is_stopped:
            frame = capture_tmux_pane(session, history_lines=lines)
            task = hub.task_for_session(session)
            frame["task"] = (
                {
                    "slug": task.slug,
                    "agent": task.agent,
                    "repo": task.repo,
                    "status": task.status,
                    "message": task.message,
                }
                if task is not None
                else None
            )
            cur_hash = str(frame["hash"])
            cur_alive = bool(frame["alive"])
            if cur_hash != last_hash or cur_alive != last_alive:
                if not self._write_sse_event("frame", frame):
                    break
                last_hash = cur_hash
                last_alive = cur_alive
                last_ping = time.monotonic()
            elif time.monotonic() - last_ping >= 15.0:
                if not self._write_sse_keepalive():
                    break
                last_ping = time.monotonic()
            ev.wait(timeout=0.18)
            ev.clear()

    # --- POST Routing ---

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/auth":
            if not self._require_csrf():
                return
            try:
                body = self._read_json_body()
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            expected = self.server.auth_token
            if not expected:
                self._send_json({"ok": True, "authenticated": True})
                return
            provided = str(body.get("token", "")).strip()
            if not hmac.compare_digest(provided, expected):
                self._send_json({"ok": False, "error": "Invalid token."}, HTTPStatus.UNAUTHORIZED)
                return
            self._send_json(
                {"ok": True, "authenticated": True},
                extra_headers=self._send_auth_cookie_header(expected),
            )
            return

        if not self._require_api_auth(mutating=True):
            return

        hub = self.server.hub
        try:
            body = self._read_json_body()

            if path == "/api/tasks/spawn":
                res = hub.spawn_task(
                    raw_slug=str(body.get("slug", "")),
                    prompt=str(body.get("prompt", "")),
                    repo=body.get("repo"),
                    agent=body.get("agent"),
                    base_ref=body.get("base_ref"),
                    fetch=bool(body.get("fetch", False)),
                )
                self._send_json(res, HTTPStatus.CREATED)
                return

            if path == "/api/reap":
                self._send_json(hub.run_reap())
                return

            if path == "/api/transfer/pull":
                res = hub.transfer_pull_async(
                    peer=str(body.get("peer", "")),
                    slug=str(body.get("slug", "")),
                    target_agent=body.get("agent"),
                    force_stop=bool(body.get("force_stop", False)),
                    force_replace=bool(body.get("force_replace", False)),
                )
                self._send_json(res, HTTPStatus.ACCEPTED)
                return

            if path == "/api/terminal/send":
                session = str(body.get("session", "")).strip()
                if not session:
                    raise ValueError("Missing session.")
                if session not in hub.allowed_tmux_sessions():
                    raise PermissionError(f"Session {session!r} is not managed by orchard.")
                keys = body.get("keys")
                if keys is not None:
                    if not isinstance(keys, list):
                        raise ValueError("keys must be a list of strings.")
                    send_tmux_keys(session, [str(k) for k in keys])
                else:
                    text = str(body.get("text", ""))
                    enter = bool(body.get("enter", True))
                    literal = bool(body.get("literal", False))
                    send_tmux_text(session, text, enter=enter, literal=literal)
                hub.notify_terminal(session)
                self._send_json({"ok": True})
                return

            if path == "/api/terminal/resize":
                session = str(body.get("session", "")).strip()
                if not session:
                    raise ValueError("Missing session.")
                if session not in hub.allowed_tmux_sessions():
                    raise PermissionError(f"Session {session!r} is not managed by orchard.")
                res = resize_tmux_window(
                    session,
                    int(body.get("cols", 100)),
                    int(body.get("rows", 35)),
                    only_if_detached=bool(body.get("only_if_detached", False)),
                )
                if res.get("resized"):
                    hub.notify_terminal(session)
                self._send_json({"ok": True, **res})
                return

            if path == "/api/attachments":
                res = hub.save_attachment(
                    filename=str(body.get("filename", "image.png")),
                    data_base64=str(body.get("data_base64", "")),
                    prefix=str(body.get("prefix", "mobile")),
                    session=str(body.get("session", "")).strip(),
                )
                self._send_json(res, HTTPStatus.CREATED)
                return

            # Task-scoped routes
            m = re.fullmatch(r"/api/tasks/([^/]+)/(attach|archive|action|status|transfer)", path)
            if m:
                slug = unquote(m.group(1))
                action = m.group(2)
                if action == "attach":
                    self._send_json(hub.attach_task(slug))
                    return
                if action == "archive":
                    res = hub.start_async_remove(
                        slug,
                        force=bool(body.get("force", False)),
                        purge=bool(body.get("purge", False)),
                    )
                    self._send_json(res, HTTPStatus.ACCEPTED)
                    return
                if action == "action":
                    action_name = str(body.get("name", "") or body.get("action", "")).strip()
                    if not action_name:
                        raise ValueError("Missing action name.")
                    res = hub.start_task_action(slug, action_name)
                    status = HTTPStatus.OK if res.get("detached") else HTTPStatus.ACCEPTED
                    self._send_json(res, status)
                    return
                if action == "status":
                    res = hub.update_task_status(
                        slug,
                        str(body.get("status", "")),
                        str(body.get("message", "")),
                    )
                    self._send_json(res)
                    return
                if action == "transfer":
                    res = hub.transfer_push_async(
                        slug,
                        peer=str(body.get("peer", "")),
                        target_agent=body.get("agent"),
                        force_stop=bool(body.get("force_stop", False)),
                        force_replace=bool(body.get("force_replace", False)),
                    )
                    self._send_json(res, HTTPStatus.ACCEPTED)
                    return

            # Archive routes
            m_arch = re.fullmatch(r"/api/archive/([^/]+)/(resume|purge|transfer)", path)
            if m_arch:
                slug = unquote(m_arch.group(1))
                action = m_arch.group(2)
                if action == "resume":
                    self._send_json(hub.resume_archived(slug))
                    return
                if action == "purge":
                    self._send_json(hub.purge_archived(slug))
                    return
                if action == "transfer":
                    res = hub.transfer_push_async(
                        slug,
                        peer=str(body.get("peer", "")),
                        target_agent=body.get("agent"),
                        force_stop=bool(body.get("force_stop", False)),
                        force_replace=bool(body.get("force_replace", False)),
                    )
                    self._send_json(res, HTTPStatus.ACCEPTED)
                    return

            # Monitor routes
            m_mon = re.fullmatch(r"/api/monitors/([^/]+)/(run|mode|pause|reset|attach)", path)
            if m_mon:
                name = unquote(m_mon.group(1))
                action = m_mon.group(2)
                if action == "run":
                    self._send_json(hub.run_monitor_async(name), HTTPStatus.ACCEPTED)
                    return
                if action == "mode":
                    mode_arg = body.get("mode")
                    mode_val = str(mode_arg) if mode_arg is not None else None
                    self._send_json(hub.toggle_monitor_mode(name, mode_val))
                    return
                if action == "pause":
                    paused_arg = body.get("paused")
                    self._send_json(
                        hub.toggle_monitor_pause(
                            name, bool(paused_arg) if paused_arg is not None else None
                        )
                    )
                    return
                if action == "reset":
                    self._send_json(hub.reset_monitor(name))
                    return
                if action == "attach":
                    self._send_json(hub.attach_monitor(name))
                    return

            # Pool routes
            m_pool = re.fullmatch(r"/api/pools/([^/]+)/release", path)
            if m_pool:
                slot = unquote(m_pool.group(1))
                self._send_json(hub.release_pool_slot(slot))
                return

            # Job routes
            m_job = re.fullmatch(r"/api/jobs/([^/]+)/cancel", path)
            if m_job:
                job_id = unquote(m_job.group(1))
                self._send_json(hub.cancel_job(job_id))
                return

            self._send_json({"ok": False, "error": "Not found."}, HTTPStatus.NOT_FOUND)
        except KeyError as exc:
            self._send_json({"ok": False, "error": str(exc).strip("'")}, HTTPStatus.NOT_FOUND)
        except PermissionError as exc:
            self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.FORBIDDEN)
        except (ValueError, WorktreeError, AgentError, BrokerError) as exc:
            self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)


def create_mobile_server(
    config: OrchardConfig,
    *,
    host: str | None = None,
    port: int | None = None,
    preview_port: int | None = None,
    refresh_seconds: float = 2.0,
    include_remote: bool = True,
    token: str | None = None,
) -> OrchardMobileServer:
    """Create and initialize a bound `OrchardMobileServer` ready to serve."""
    host_spec = host if host is not None else config.mobile.host
    bind_port = port if port is not None else config.mobile.port
    if preview_port is not None:
        bind_preview_port = preview_port
    elif config.mobile.preview_port is not None:
        bind_preview_port = config.mobile.preview_port
    elif port is not None:
        bind_preview_port = 0 if port == 0 else (port + 1 if port < 65535 else BASE_MOBILE_PORT + 1)
    else:
        bind_preview_port = config.mobile.effective_preview_port
    auth_token = token if token is not None else config.mobile.token

    bind_host, tailnet_info = resolve_bind_target(host_spec)
    hub = MobileStateHub(
        config,
        refresh_seconds=refresh_seconds,
        include_remote=include_remote,
        tailnet_info=tailnet_info,
    )
    try:
        server = OrchardMobileServer(
            (bind_host, bind_port),
            hub,
            auth_token=auth_token,
            preview_port=bind_preview_port,
        )
    except OSError as exc:
        raise MobileServerError(
            f"Failed to bind mobile server on {bind_host}:{bind_port}: {exc}"
        ) from exc
    return server


def start_mobile_server_background(
    config: OrchardConfig,
    *,
    host: str | None = None,
    port: int | None = None,
    preview_port: int | None = None,
    refresh_seconds: float = 2.0,
    include_remote: bool = True,
    token: str | None = None,
) -> tuple[OrchardMobileServer, threading.Thread]:
    """Start the mobile server in a daemon thread (used by `orchard tui --mobile` and tests)."""
    server = create_mobile_server(
        config,
        host=host,
        port=port,
        preview_port=preview_port,
        refresh_seconds=refresh_seconds,
        include_remote=include_remote,
        token=token,
    )
    server.hub.start()
    server.start_preview_server()
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.25},
        name="orchard-mobile-http",
        daemon=True,
    )
    thread.start()
    return server, thread


start_mobile_server = start_mobile_server_background


def run_mobile_server(
    config: OrchardConfig,
    *,
    host: str | None = None,
    port: int | None = None,
    refresh_seconds: float = 2.0,
    include_remote: bool = True,
    token: str | None = None,
    random_token: bool = False,
) -> int:
    """Run the mobile client HTTP/SSE server in the foreground until Ctrl-C."""
    from rich.console import Console
    from rich.panel import Panel

    console = Console()
    effective_token = (
        secrets.token_urlsafe(24)
        if random_token
        else (token if token is not None else config.mobile.token)
    )
    server = create_mobile_server(
        config,
        host=host,
        port=port,
        refresh_seconds=refresh_seconds,
        include_remote=include_remote,
        token=effective_token,
    )
    server.hub.start()
    server.start_preview_server()

    urls = server.access_urls()
    lines = [
        f"[bold green]Listening on[/bold green] {server.bind_host}:{server.bind_port} "
        f"(previews: {server.bind_host}:{server.preview_port})"
    ]
    for idx, url in enumerate(urls):
        label = "Tailnet URL" if idx == 0 else "MagicDNS URL"
        display_url = f"{url}/?token={effective_token}" if effective_token else url
        lines.append(f"  [bold]{label}:[/bold] [cyan]{display_url}[/cyan]")
    if server.preview_port:
        info = server.hub.tailnet_info
        pv_host = info.dns_name if (info and info.dns_name) else server.bind_host
        pv_url = f"http://{pv_host}:{server.preview_port}/preview/"
        if effective_token:
            pv_url = f"{pv_url}?token={effective_token}"
        lines.append(f"  [bold]Previews URL:[/bold] [cyan]{pv_url}[/cyan]")
    if effective_token:
        lines.append("  [dim]Auth token enabled (cookie set automatically via magic URL).[/dim]")
    else:
        lines.append(
            "  [dim]Bound to tailnet interface with same-origin CSRF protection "
            "(pass --random-token or set [mobile].token for extra token auth).[/dim]"
        )
    if server.bind_host == "0.0.0.0" and not effective_token:
        lines.append(
            "  [bold yellow]Warning:[/bold yellow] Bound to 0.0.0.0 without an auth token!"
        )
    lines.append("  [dim]Press Ctrl-C to stop.[/dim]")
    console.print(
        Panel("\n".join(lines), title=f"orchard ({config.context}) mobile", border_style="cyan")
    )

    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        console.print(f"\n[dim]Shutting down orchard ({config.context}) mobile…[/dim]")
    finally:
        server.hub.stop()
        server.server_close()
    return 0


def _resolve_persistent_orchard_cmd(config: OrchardConfig) -> str:
    """Resolve an `orchard` command suitable for persistent user services."""
    found = shutil.which("orchard")
    if found:
        try:
            resolved = Path(found).resolve()
            if not resolved.is_relative_to(config.paths.worktrees_dir.resolve()):
                return shlex.quote(found)
        except OSError:
            return shlex.quote(found)
    local_bin = Path.home() / ".local" / "bin" / "orchard"
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return shlex.quote(str(local_bin))
    return f"{shlex.quote(sys.executable)} -m orchard.cli"


def install_mobile_service(
    config: OrchardConfig,
    *,
    host: str | None = None,
    port: int | None = None,
    enable: bool = True,
    platform: str | None = None,
) -> tuple[Path, str]:
    """Install an always-on user service for `orchard mobile` (LaunchAgent or systemd)."""
    plat = platform or sys.platform
    bind_host = host if host is not None else config.mobile.host
    bind_port = port if port is not None else config.mobile.port
    orchard_bin = _resolve_persistent_orchard_cmd(config)
    cmd_args = (
        f"{orchard_bin} --config {shlex.quote(str(config.config_path))} mobile "
        f"--host {shlex.quote(bind_host)} --port {bind_port}"
    )

    if plat == "darwin":
        label = f"{config.launchd_label_prefix}.mobile"
        agents_dir = Path.home() / "Library" / "LaunchAgents"
        agents_dir.mkdir(parents=True, exist_ok=True)
        plist_path = agents_dir / f"{label}.plist"
        log_path = config.paths.state_dir / "mobile.log"
        config.paths.state_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "Label": label,
            "ProgramArguments": ["/bin/zsh", "-lc", cmd_args],
            "EnvironmentVariables": {
                "ORCHARD_CONFIG": str(config.config_path),
                "ORCHARD_CONTEXT": config.context,
                "PATH": os.environ.get(
                    "PATH", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
                ),
            },
            # Target the per-user Background domain (`user/<uid>`) so the service loads
            # reliably over SSH / headless Macs without requiring an active GUI session
            # and never double-launches alongside an Aqua session.
            "LimitLoadToSessionType": "Background",
            "RunAtLoad": True,
            "KeepAlive": True,
            "ThrottleInterval": 5,
            "StandardOutPath": str(log_path),
            "StandardErrorPath": str(log_path),
        }
        plist_path.write_bytes(plistlib.dumps(payload))
        note = f"Wrote {plist_path}."
        if enable and shutil.which("launchctl"):
            uid = os.getuid()
            domain = f"user/{uid}"
            unloaded_existing = False
            for old_domain in (domain, f"gui/{uid}"):
                bo = subprocess.run(
                    ["launchctl", "bootout", f"{old_domain}/{label}"],
                    capture_output=True,
                    check=False,
                )
                if bo.returncode == 0:
                    unloaded_existing = True
            subprocess.run(
                ["launchctl", "enable", f"{domain}/{label}"],
                capture_output=True,
                check=False,
            )
            boot = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="")
            attempts = 5 if unloaded_existing else 1
            for attempt in range(attempts):
                boot = subprocess.run(
                    ["launchctl", "bootstrap", domain, str(plist_path)],
                    text=True,
                    capture_output=True,
                )
                if boot.returncode == 0 or attempt + 1 >= attempts:
                    break
                time.sleep(0.25)
            if boot.returncode == 0:
                note += f" Loaded {label} in {domain} via launchctl (log: {log_path})."
            else:
                note += f" (launchctl bootstrap failed: {boot.stderr.strip() or boot.returncode})"
        return plist_path, note

    unit_name = f"{config.systemd_unit_prefix}-mobile.service"
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    service_path = unit_dir / unit_name
    service_body = (
        "[Unit]\n"
        f"Description=Orchard ({config.context}) Mobile Web Client\n"
        "After=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        "Restart=on-failure\n"
        "RestartSec=5\n"
        f"Environment=ORCHARD_CONFIG={config.config_path}\n"
        f"Environment=ORCHARD_CONTEXT={config.context}\n"
        f"ExecStart=/usr/bin/env bash -lc {shlex.quote(cmd_args)}\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )
    service_path.write_text(service_body, encoding="utf-8")
    note = f"Wrote {service_path}."
    if enable and shutil.which("systemctl"):
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, check=False)
        en = subprocess.run(
            ["systemctl", "--user", "enable", "--now", unit_name],
            text=True,
            capture_output=True,
        )
        if en.returncode == 0:
            note += f" Enabled and started {unit_name}."
        else:
            note += f" (systemctl enable failed: {en.stderr.strip() or en.returncode})"
    return service_path, note
