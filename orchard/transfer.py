"""Cross-machine task transfer over SSH.

Transfers an orchard task's git branch, uncommitted tracked WIP, untracked files,
task metadata, and agent conversation state (native resume for agy, claude,
and codex, with an automatic context-handoff fallback when switching agents).
"""

from __future__ import annotations

import io
import json
import os
import re
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from orchard.agents import (
    kill_tmux_session,
    lookup_agy_conversation_id,
    spawn_agent_tmux,
    supported_agents,
    tmux_session_exists,
    tmux_session_name,
)
from orchard.broker import PoolBroker
from orchard.config import OrchardConfig, PeerConfig
from orchard.lifecycle import archive_task, purge_active_task, purge_archived_task
from orchard.reaper import _capture_pane_text, classify_pane
from orchard.tasks import (
    STATUS_RUNNING,
    STATUS_STOPPED,
    TaskRecord,
    TaskStore,
    sanitize_slug,
)
from orchard.worktree import (
    archive_wip_ref_name,
    create_ephemeral_worktree,
    delete_archive_wip_ref,
    remove_ephemeral_worktree,
)

TRANSFER_FORMAT_VERSION = 1
DEFAULT_MAX_UNTRACKED_BYTES = 50 * 1024 * 1024  # 50 MiB
_EXCLUDED_UNTRACKED_EXACT = frozenset({".env.local"})
_EXCLUDED_UNTRACKED_PREFIXES = (".git/", "node_modules/", ".venv/", "__pycache__/")
_TRANSFERRED_PREFIX = "Transferred to "
_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SAFE_TRANSFER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


class TransferError(RuntimeError):
    """Raised when exporting, importing, or transferring a task fails."""


@dataclass
class TransferResult:
    slug: str
    target_slug: str
    peer: str
    direction: str  # "push" | "pull"
    agent: str
    repo: str
    branch: str
    worktree: str
    tmux_session: str
    restored_wip: bool = False
    untracked_count: int = 0
    conversation_mode: str = "fresh"  # agy_native | claude_native | codex_native | handoff | fresh
    conversation_id: str = ""
    source_archived: bool = False
    source_purged: bool = False
    started: bool = True
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# Validation, agent data directories & protobuf / JSONL rewriting helpers
# ---------------------------------------------------------------------------


def _validate_session_id(session_id: str) -> str:
    clean = session_id.strip()
    if not clean or ".." in clean or not _SAFE_SESSION_ID_RE.match(clean):
        raise TransferError(f"Unsafe session conversation_id: {session_id!r}")
    return clean


def _validate_transfer_id(transfer_id: str) -> str:
    clean = transfer_id.strip()
    if not clean or not _SAFE_TRANSFER_ID_RE.match(clean):
        raise TransferError(f"Invalid transfer_id: {transfer_id!r}")
    return clean


def _validate_codex_rel_path(rel_path: str) -> Path:
    if not rel_path or rel_path.startswith("/") or "\\" in rel_path:
        raise TransferError(f"Unsafe Codex session relative path: {rel_path!r}")
    p = Path(rel_path)
    if p.is_absolute() or not p.parts or any(part in ("", ".", "..") for part in p.parts):
        raise TransferError(f"Unsafe Codex session relative path: {rel_path!r}")
    if p.suffix != ".jsonl":
        raise TransferError(f"Unexpected Codex session file extension: {rel_path!r}")
    return p


def _ensure_under_dir(path: Path, root: Path, label: str) -> Path:
    root_resolved = root.resolve()
    target_resolved = path.resolve()
    try:
        target_resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise TransferError(f"{label} escapes expected directory: {path}") from exc
    return target_resolved


def agy_data_dir() -> Path:
    raw = os.environ.get("ANTIGRAVITY_DATA_DIR")
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".gemini" / "antigravity-cli"


def claude_data_dir() -> Path:
    raw = os.environ.get("CLAUDE_CONFIG_DIR")
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".claude"


def codex_data_dir() -> Path:
    raw = os.environ.get("CODEX_HOME")
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".codex"


def encode_claude_project_dir(worktree_path: str) -> str:
    """Encode an absolute path the same way Claude Code names ~/.claude/projects/<dir>."""
    return re.sub(r"[^A-Za-z0-9]", "-", worktree_path)


def _encode_varint(n: int) -> bytes:
    if n < 0:
        raise ValueError(f"Negative protobuf varint: {n}")
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _decode_varint(buf: bytes, pos: int) -> tuple[int, int]:
    shift = 0
    val = 0
    n = len(buf)
    while True:
        if pos >= n:
            raise ValueError("Truncated protobuf varint")
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
        if shift > 64:
            raise ValueError("Protobuf varint overflow")


def rewrite_protobuf_bytes(
    buf: bytes,
    replacements: list[tuple[bytes, bytes]],
) -> tuple[bytes, int]:
    """Recursively rewrite string/bytes occurrences in standard protobuf wire format.

    Re-encodes length-delimited varint lengths on every enclosing message so
    replacements with different byte lengths (e.g. /home/... vs /Users/...) stay valid.
    """
    active = [(old, new) for old, new in replacements if old and old != new]
    if not active:
        return buf, 0

    pos = 0
    n = len(buf)
    out = bytearray()
    changes = 0
    while pos < n:
        tag_start = pos
        tag, pos = _decode_varint(buf, pos)
        field_num = tag >> 3
        wire = tag & 0x7
        if field_num == 0:
            raise ValueError("Invalid protobuf field number 0")
        if wire == 0:
            _, pos = _decode_varint(buf, pos)
            out.extend(buf[tag_start:pos])
        elif wire == 1:
            if pos + 8 > n:
                raise ValueError("Truncated protobuf fixed64")
            pos += 8
            out.extend(buf[tag_start:pos])
        elif wire == 5:
            if pos + 4 > n:
                raise ValueError("Truncated protobuf fixed32")
            pos += 4
            out.extend(buf[tag_start:pos])
        elif wire == 2:
            length, val_start = _decode_varint(buf, pos)
            val_end = val_start + length
            if val_end > n:
                raise ValueError("Truncated protobuf length-delimited field")
            val = buf[val_start:val_end]
            pos = val_end
            if any(old in val for old, _ in active):
                rewritten_nested: tuple[bytes, int] | None = None
                try:
                    sub_out, sub_changes = rewrite_protobuf_bytes(val, active)
                    if sub_changes > 0:
                        rewritten_nested = (sub_out, sub_changes)
                except ValueError:
                    pass
                if rewritten_nested is not None:
                    new_val, sub_c = rewritten_nested
                    changes += sub_c
                else:
                    new_val = val
                    for old, new in active:
                        cnt = new_val.count(old)
                        if cnt:
                            new_val = new_val.replace(old, new)
                            changes += cnt
                out.extend(_encode_varint(tag))
                out.extend(_encode_varint(len(new_val)))
                out.extend(new_val)
            else:
                out.extend(buf[tag_start:pos])
        else:
            raise ValueError(f"Unsupported protobuf wire type {wire}")
    return bytes(out), changes


def _path_to_file_uri(path_str: str) -> str:
    clean = path_str.rstrip("/") or "/"
    try:
        return Path(clean).as_uri()
    except ValueError:
        return f"file://{clean}"


def rewrite_agy_conversation_workspace(
    db_path: Path,
    old_worktrees: list[str],
    new_worktree: Path,
) -> int:
    """Update workspace file:// URIs inside agy's trajectory_metadata_blob."""
    if not db_path.exists():
        return 0
    new_uri = _path_to_file_uri(str(new_worktree.resolve())).encode("utf-8")
    seen_old: set[bytes] = set()
    replacements: list[tuple[bytes, bytes]] = []
    for old_wt in old_worktrees:
        if not old_wt:
            continue
        for candidate in (_path_to_file_uri(old_wt), f"file://{old_wt.rstrip('/')}"):
            b = candidate.encode("utf-8")
            if b not in seen_old and b != new_uri:
                seen_old.add(b)
                replacements.append((b, new_uri))
    if not replacements:
        return 0

    # Replace longer prefixes first in case one is a prefix of another.
    replacements.sort(key=lambda pair: len(pair[0]), reverse=True)

    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT data FROM trajectory_metadata_blob WHERE id = 'main'").fetchone()
        if row is None or not isinstance(row[0], (bytes, bytearray)):
            return 0
        new_data, count = rewrite_protobuf_bytes(bytes(row[0]), replacements)
        if count > 0:
            conn.execute(
                "UPDATE trajectory_metadata_blob SET data = ? WHERE id = 'main'",
                (new_data,),
            )
            conn.commit()
        return count
    finally:
        conn.close()


def _snapshot_sqlite_db(src_db: Path, dst_db: Path) -> None:
    """Create a clean, WAL-flushed single-file copy of a SQLite database."""
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    if dst_db.exists():
        dst_db.unlink()
    src_conn = sqlite3.connect(src_db)
    try:
        dst_conn = sqlite3.connect(dst_db)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
    finally:
        src_conn.close()


def _rewrite_path_prefix(value: str, old_prefixes: list[str], new_prefix: str) -> str:
    for old in old_prefixes:
        old_clean = old.rstrip("/")
        if not old_clean:
            continue
        if value == old_clean:
            return new_prefix
        if value.startswith(old_clean + "/"):
            return new_prefix + value[len(old_clean) :]
    return value


def rewrite_claude_jsonl_cwd(
    src_jsonl: Path,
    dst_jsonl: Path,
    old_worktrees: list[str],
    new_worktree: Path,
) -> int:
    """Copy a Claude Code session JSONL while rewriting `cwd` to the target worktree."""
    dst_jsonl.parent.mkdir(parents=True, exist_ok=True)
    new_wt = str(new_worktree.resolve())
    old_list = sorted({p.rstrip("/") for p in old_worktrees if p}, key=len, reverse=True)
    rewrites = 0
    out_lines: list[str] = []
    for raw_line in src_jsonl.read_text(encoding="utf-8", errors="replace").splitlines():
        if not raw_line.strip():
            continue
        try:
            obj = json.loads(raw_line)
        except json.JSONDecodeError:
            out_lines.append(raw_line)
            continue
        if isinstance(obj, dict) and isinstance(obj.get("cwd"), str):
            updated = _rewrite_path_prefix(obj["cwd"], old_list, new_wt)
            if updated != obj["cwd"]:
                obj["cwd"] = updated
                rewrites += 1
        out_lines.append(json.dumps(obj, ensure_ascii=False))
    dst_jsonl.write_text("\n".join(out_lines) + ("\n" if out_lines else ""), encoding="utf-8")
    return rewrites


def rewrite_codex_jsonl_cwd(
    src_jsonl: Path,
    dst_jsonl: Path,
    old_worktrees: list[str],
    new_worktree: Path,
) -> int:
    """Copy a Codex CLI rollout JSONL while rewriting session_meta `cwd` to the target worktree."""
    dst_jsonl.parent.mkdir(parents=True, exist_ok=True)
    new_wt = str(new_worktree.resolve())
    old_list = sorted({p.rstrip("/") for p in old_worktrees if p}, key=len, reverse=True)
    rewrites = 0
    out_lines: list[str] = []
    for raw_line in src_jsonl.read_text(encoding="utf-8", errors="replace").splitlines():
        if not raw_line.strip():
            continue
        try:
            obj = json.loads(raw_line)
        except json.JSONDecodeError:
            out_lines.append(raw_line)
            continue
        if isinstance(obj, dict):
            if isinstance(obj.get("cwd"), str):
                updated = _rewrite_path_prefix(obj["cwd"], old_list, new_wt)
                if updated != obj["cwd"]:
                    obj["cwd"] = updated
                    rewrites += 1
            payload = obj.get("payload")
            if isinstance(payload, dict) and isinstance(payload.get("cwd"), str):
                updated = _rewrite_path_prefix(payload["cwd"], old_list, new_wt)
                if updated != payload["cwd"]:
                    payload["cwd"] = updated
                    rewrites += 1
        out_lines.append(json.dumps(obj, ensure_ascii=False))
    dst_jsonl.write_text("\n".join(out_lines) + ("\n" if out_lines else ""), encoding="utf-8")
    return rewrites


# ---------------------------------------------------------------------------
# Git & SSH helpers
# ---------------------------------------------------------------------------


def _run_git(
    repo: Path,
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=merged_env,
        text=True,
        capture_output=True,
    )
    if check and proc.returncode != 0:
        raise TransferError(
            f"git {' '.join(args)} in {repo} failed (exit {proc.returncode}): {proc.stderr.strip()}"
        )
    return proc


def _remote_git_url(ssh_host: str, remote_repo: str) -> str:
    if remote_repo.startswith("~/"):
        return f"ssh://{ssh_host}/{remote_repo}"
    if remote_repo.startswith("/"):
        return f"ssh://{ssh_host}{remote_repo}"
    return f"ssh://{ssh_host}/{remote_repo}"


def _new_transfer_id() -> str:
    return uuid.uuid4().hex[:12]


def _remote_orchard_shell_cmd(peer: PeerConfig, sub_args: list[str]) -> str:
    """Build a login-shell command string that invokes `orchard` on *peer*."""
    path_prefix = 'export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"; '
    if peer.orchard_bin.startswith("~/"):
        orchard_expr = f'"$HOME/"{shlex.quote(peer.orchard_bin[2:])}'
    else:
        orchard_expr = shlex.quote(peer.orchard_bin)
    parts: list[str] = [orchard_expr]
    if peer.orchard_config:
        if peer.orchard_config.startswith("~/"):
            cfg_expr = f'"$HOME/"{shlex.quote(peer.orchard_config[2:])}'
        else:
            cfg_expr = shlex.quote(peer.orchard_config)
        parts.extend(["--config", cfg_expr])
    elif peer.orchard_context:
        parts.extend(["--context", shlex.quote(peer.orchard_context)])
    parts.extend(shlex.quote(arg) for arg in sub_args)
    return path_prefix + " ".join(parts)


def _run_remote_orchard(
    peer: PeerConfig,
    sub_args: list[str],
    *,
    stdin_bytes: bytes | None = None,
    timeout: float = 120.0,
) -> subprocess.CompletedProcess[bytes]:
    remote_cmd = _remote_orchard_shell_cmd(peer, sub_args)
    ssh_cmd = [
        "ssh",
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "ServerAliveInterval=30",
        "-o",
        "ServerAliveCountMax=3",
        peer.ssh_host,
        f"bash -lc {shlex.quote(remote_cmd)}",
    ]
    try:
        return subprocess.run(
            ssh_cmd,
            input=stdin_bytes,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise TransferError(
            f"Timed out running remote orchard command on {peer.name!r} ({peer.ssh_host})"
        ) from exc
    except OSError as exc:
        raise TransferError(f"Failed to invoke ssh to {peer.ssh_host!r}: {exc}") from exc


def _parse_json_stdout(proc: subprocess.CompletedProcess[bytes], context: str) -> dict[str, Any]:
    stderr_text = proc.stderr.decode("utf-8", errors="replace").strip()
    stdout_text = proc.stdout.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        detail = stderr_text or stdout_text or f"exit {proc.returncode}"
        try:
            err_obj = json.loads(stdout_text)
            if isinstance(err_obj, dict) and err_obj.get("error"):
                detail = str(err_obj["error"])
        except json.JSONDecodeError:
            pass
        raise TransferError(f"{context} failed: {detail}")
    try:
        data = json.loads(stdout_text)
    except json.JSONDecodeError as exc:
        raise TransferError(
            f"{context} returned invalid JSON: {stdout_text[:200]!r}"
            + (f" (stderr: {stderr_text[:200]})" if stderr_text else "")
        ) from exc
    if not isinstance(data, dict):
        raise TransferError(f"{context} returned unexpected JSON payload")
    return data


def _branch_checked_out_worktree(main_repo: Path, branch: str) -> str | None:
    """Return the worktree path if *branch* is currently checked out, else None."""
    proc = _run_git(main_repo, ["worktree", "list", "--porcelain"], check=False)
    if proc.returncode != 0:
        return None
    target_ref = f"refs/heads/{branch}"
    current_wt = ""
    for line in proc.stdout.splitlines():
        if line.startswith("worktree "):
            current_wt = line[len("worktree ") :].strip()
        elif line.startswith("branch ") and line[len("branch ") :].strip() == target_ref:
            return current_wt or "(unknown)"
        elif not line.strip():
            current_wt = ""
    return None


def _branch_exists(main_repo: Path, branch: str) -> str:
    """Return the tip SHA if `refs/heads/<branch>` exists, else empty string."""
    proc = _run_git(
        main_repo, ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], check=False
    )
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _list_untracked_files(worktree: Path) -> list[str]:
    """Return relative paths of untracked, non-ignored files in *worktree*."""
    proc = subprocess.run(
        ["git", "-C", str(worktree), "ls-files", "--others", "--exclude-standard", "-z"],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return []
    raw_items = proc.stdout.split(b"\x00")
    out: list[str] = []
    for raw in raw_items:
        if not raw:
            continue
        rel = raw.decode("utf-8", errors="surrogateescape")
        if rel in _EXCLUDED_UNTRACKED_EXACT:
            continue
        if any(rel.startswith(prefix) for prefix in _EXCLUDED_UNTRACKED_PREFIXES):
            continue
        out.append(rel)
    return out


# ---------------------------------------------------------------------------
# Agent session discovery & handoff extraction
# ---------------------------------------------------------------------------


def _find_claude_session_file(
    worktrees: list[str],
    conversation_id: str = "",
    *,
    allow_worktree_scan: bool = True,
    exclude_id: str = "",
    min_mtime: float = 0.0,
) -> tuple[str, Path] | None:
    projects_dir = claude_data_dir() / "projects"
    if not projects_dir.exists():
        return None

    candidate_dirs: list[Path] = []
    seen: set[Path] = set()
    for wt in worktrees:
        if not wt:
            continue
        d = projects_dir / encode_claude_project_dir(wt)
        if d.is_dir() and d not in seen:
            seen.add(d)
            candidate_dirs.append(d)

    if conversation_id:
        safe_cid = _validate_session_id(conversation_id)
        for d in candidate_dirs:
            exact = d / f"{safe_cid}.jsonl"
            if exact.is_file():
                return safe_cid, exact
        for exact in projects_dir.glob(f"*/{safe_cid}.jsonl"):
            if exact.is_file():
                return safe_cid, exact
        return None

    if not allow_worktree_scan:
        return None

    best: Path | None = None
    best_mtime = -1.0
    for d in candidate_dirs:
        files = [p for p in d.glob("*.jsonl") if p.is_file()]
        non_sub = [p for p in files if not p.name.startswith("agent-")]
        pool = non_sub or files
        for p in pool:
            if exclude_id and p.stem == exclude_id:
                continue
            try:
                mt = p.stat().st_mtime
            except OSError:
                continue
            if min_mtime > 0.0 and mt < min_mtime:
                continue
            if mt > best_mtime:
                best_mtime = mt
                best = p
    if best is not None:
        return best.stem, best
    return None


def _find_codex_session_file(
    worktrees: list[str],
    conversation_id: str = "",
    *,
    allow_worktree_scan: bool = True,
    exclude_id: str = "",
    min_mtime: float = 0.0,
) -> tuple[str, Path, str] | None:
    """Locate a Codex CLI rollout JSONL, returning (session_id, path, rel_path_under_sessions)."""
    sessions_dir = codex_data_dir() / "sessions"
    if not sessions_dir.exists():
        return None

    safe_cid = _validate_session_id(conversation_id) if conversation_id else ""
    if not safe_cid and not allow_worktree_scan:
        return None

    wt_set = {w.rstrip("/") for w in worktrees if w}
    candidates = sorted(
        (p for p in sessions_dir.rglob("*.jsonl") if p.is_file()),
        key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
        reverse=True,
    )

    for p in candidates:
        rel = p.relative_to(sessions_dir).as_posix()
        if safe_cid:
            if safe_cid in p.stem:
                return safe_cid, p, rel
            continue
        if min_mtime > 0.0:
            try:
                if p.stat().st_mtime < min_mtime:
                    continue
            except OSError:
                continue
        try:
            with p.open("r", encoding="utf-8", errors="replace") as fh:
                first_line = fh.readline().strip()
        except OSError:
            continue
        if not first_line:
            continue
        try:
            meta = json.loads(first_line)
        except json.JSONDecodeError:
            continue
        if not isinstance(meta, dict):
            continue
        payload = meta.get("payload") if isinstance(meta.get("payload"), dict) else meta
        cwd = str(payload.get("cwd", "")).rstrip("/")
        sid = str(payload.get("id", "")).strip()
        if cwd and cwd in wt_set:
            if not sid:
                m = re.search(r"([0-9a-f]{8}-[0-9a-f-]{27,})$", p.stem)
                sid = m.group(1) if m else p.stem
            if exclude_id and sid == exclude_id:
                continue
            return sid, p, rel
    return None


def lookup_agent_session_id(
    agent: str,
    worktree: Path,
    *,
    exclude_id: str = "",
    min_mtime: float = 0.0,
) -> str:
    """Best-effort lookup of the current agy, Claude, or Codex session ID for a worktree."""
    if agent == "agy":
        cid = lookup_agy_conversation_id(worktree)
        return "" if (exclude_id and cid == exclude_id) else cid
    candidates = list(dict.fromkeys([str(worktree), str(worktree.resolve())]))
    if agent == "claude":
        found = _find_claude_session_file(
            candidates,
            allow_worktree_scan=True,
            exclude_id=exclude_id,
            min_mtime=min_mtime,
        )
        return found[0] if found is not None else ""
    if agent == "codex":
        found = _find_codex_session_file(
            candidates,
            allow_worktree_scan=True,
            exclude_id=exclude_id,
            min_mtime=min_mtime,
        )
        return found[0] if found is not None else ""
    return ""


def lookup_prior_conversation_id(agent: str, worktree: Path) -> str:
    """Snapshot the latest pre-existing session ID on *worktree* before spawning a new task."""
    return lookup_agent_session_id(agent, worktree)


def _extract_transcript_excerpt(
    agent: str,
    *,
    agy_brain_dir: Path | None = None,
    jsonl_file: Path | None = None,
    max_chars: int = 4000,
) -> str:
    """Best-effort compact excerpt of recent turns for cross-agent handoff."""
    lines: list[str] = []
    if agent == "agy" and agy_brain_dir is not None:
        transcript = agy_brain_dir / ".system_generated" / "logs" / "transcript.jsonl"
        if transcript.is_file():
            try:
                raw_lines = transcript.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                raw_lines = []
            for raw in raw_lines[-20:]:
                try:
                    entry = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue
                role = str(entry.get("role") or entry.get("type") or "").strip()
                text = str(entry.get("content") or entry.get("text") or "").strip()
                if text:
                    lines.append(f"[{role or 'turn'}] {text[:400]}")
    elif jsonl_file is not None and jsonl_file.is_file():
        try:
            raw_lines = jsonl_file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            raw_lines = []
        for raw in raw_lines[-25:]:
            try:
                entry = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            role = str(entry.get("type") or entry.get("role") or "").strip()
            msg = entry.get("message")
            content = ""
            if isinstance(msg, dict):
                raw_c = msg.get("content", "")
                if isinstance(raw_c, str):
                    content = raw_c
                elif isinstance(raw_c, list):
                    parts = [
                        str(item.get("text", ""))
                        for item in raw_c
                        if isinstance(item, dict) and item.get("type") == "text"
                    ]
                    content = "\n".join(p for p in parts if p)
            elif isinstance(entry.get("content"), str):
                content = entry["content"]
            content = content.strip()
            if content:
                lines.append(f"[{role or 'msg'}] {content[:400]}")

    joined = "\n".join(lines).strip()
    if len(joined) > max_chars:
        joined = joined[-max_chars:]
    return joined


def _build_handoff_prompt(
    task: TaskRecord,
    *,
    source_host: str,
    git_log: str,
    git_status: str,
    transcript_excerpt: str,
) -> str:
    sections = [
        f"This task (`{task.slug}`) was transferred from `{source_host}` onto this machine "
        f"on branch `{task.branch}`.",
        f"## Original Task Prompt\n{task.prompt or '(none)'}",
    ]
    if task.message:
        sections.append(f"## Last Status\n`{task.status}` — {task.message}")
    if git_log.strip():
        sections.append(f"## Recent Commits on Branch\n```\n{git_log.strip()}\n```")
    if git_status.strip():
        sections.append(f"## Restored Working Tree State\n```\n{git_status.strip()}\n```")
    if transcript_excerpt.strip():
        sections.append(
            f"## Recent Conversation Excerpt (from {task.agent})\n{transcript_excerpt.strip()}"
        )
    sections.append(
        "Inspect the current working tree and git diff, then continue the task from where the "
        "previous machine left off."
    )
    return "\n\n".join(sections)


# ---------------------------------------------------------------------------
# Preflight, inspect, export, import, and finalize primitives
# ---------------------------------------------------------------------------


def preflight_target(
    config: OrchardConfig,
    *,
    slug: str,
    repo: str,
    agent: str,
    branch: str = "",
    force: bool = False,
) -> dict[str, Any]:
    """Validate that this machine can receive a transferred task."""
    clean_slug = sanitize_slug(slug)
    allowed_agents = supported_agents(config)
    if agent not in allowed_agents:
        raise TransferError(f"Unsupported agent {agent!r}; choose from {', '.join(allowed_agents)}")
    agent_bin = config.agents[agent].command[0] if agent in config.agents else agent
    if not shutil.which(agent_bin):
        raise TransferError(
            f"Agent binary {agent_bin!r} is not installed on PATH on {socket.gethostname()}. "
            f"Pass `--agent <installed-agent>` to switch agents with a handoff summary."
        )

    store = TaskStore(config)
    if store.get(clean_slug) is not None:
        raise TransferError(
            f"Active task {clean_slug!r} already exists on {socket.gethostname()}. "
            f"Pass `--as <new-slug>` or archive/remove it first."
        )
    archived = store.get_archived(clean_slug)
    is_roundtrip_archive = archived is not None and archived.message.startswith(_TRANSFERRED_PREFIX)
    if archived is not None and not force and not is_roundtrip_archive:
        raise TransferError(
            f"Archived task {clean_slug!r} already exists on {socket.gethostname()}. "
            f"Pass `--as <new-slug>`, `--force`, or run `orchard rm {clean_slug} --purge` there."
        )

    try:
        repo_cfg = config.repo_config(repo)
    except KeyError as exc:
        raise TransferError(str(exc)) from exc
    if not repo_cfg.path.exists() or not (repo_cfg.path / ".git").exists():
        raise TransferError(
            f"Repo {repo!r} is not checked out at {repo_cfg.path} on {socket.gethostname()}"
        )

    check_branch = branch or f"{config.defaults.branch_prefix}/{clean_slug}"
    checked_out = _branch_checked_out_worktree(repo_cfg.path, check_branch)
    if checked_out is not None:
        raise TransferError(
            f"Branch {check_branch!r} is already checked out at {checked_out} on "
            f"{socket.gethostname()}. Pass `--branch <name>` or `--as <new-slug>`."
        )

    existing_branch_sha = _branch_exists(repo_cfg.path, check_branch)
    if existing_branch_sha and not force:
        allowed_roundtrip_branch = is_roundtrip_archive and archived.branch == check_branch
        if not allowed_roundtrip_branch:
            raise TransferError(
                f"Branch {check_branch!r} already exists on {socket.gethostname()} "
                f"(at {existing_branch_sha[:8]}). Pass `--branch <name>`, `--as <new-slug>`, "
                "or `--force` to replace it."
            )

    return {
        "ok": True,
        "context": config.context,
        "slug": clean_slug,
        "repo": repo_cfg.name,
        "repo_path": str(repo_cfg.path),
        "base_ref": repo_cfg.base_ref,
        "agent": agent,
        "hostname": socket.gethostname(),
        "platform": sys.platform,
    }


def _resolve_local_task(store: TaskStore, slug: str) -> tuple[TaskRecord, bool]:
    """Return `(task, is_archived)` or raise TransferError."""
    active = store.get(slug)
    if active is not None:
        return active, False
    archived = store.get_archived(slug)
    if archived is not None:
        return archived, True
    raise TransferError(f"Unknown task {slug!r} (checked active and archived tasks)")


def _pane_activity_state(task: TaskRecord) -> str:
    if not tmux_session_exists(task.tmux_session):
        return "stopped"
    pane_text = _capture_pane_text(task.tmux_session)
    if pane_text is None:
        return "unknown"
    return classify_pane(pane_text)


def _check_not_mid_turn(task: TaskRecord, *, force: bool) -> None:
    if force:
        return
    state = _pane_activity_state(task)
    if state in ("active", "bg_active"):
        raise TransferError(
            f"Task {task.slug!r} is actively executing a turn ({state}). "
            "Wait for it to become idle or pass `--force` to stop and transfer anyway."
        )


def inspect_task_for_export(config: OrchardConfig, slug: str) -> dict[str, Any]:
    """Read-only inspection of a task before pull-mode preflight (never stops tmux)."""
    store = TaskStore(config)
    task, is_archived = _resolve_local_task(store, slug)
    pane_state = "archived" if is_archived else _pane_activity_state(task)
    return {
        "ok": True,
        "slug": task.slug,
        "repo": task.repo,
        "agent": task.agent,
        "branch": task.branch,
        "is_archived": is_archived,
        "pane_state": pane_state,
        "is_active_turn": pane_state in ("active", "bg_active"),
    }


def list_tasks_for_transfer(config: OrchardConfig) -> dict[str, Any]:
    """Read-only listing of local active & archived tasks for remote pull pickers."""
    store = TaskStore(config)

    def _entry(task: TaskRecord, *, archived: bool) -> dict[str, Any]:
        return {
            "slug": task.slug,
            "repo": task.repo,
            "agent": task.agent,
            "branch": task.branch,
            "status": "archived" if archived else task.status,
            "message": task.message,
            "prompt": task.prompt,
            "updated_at": task.updated_at,
            "archived": archived,
        }

    return {
        "ok": True,
        "hostname": socket.gethostname(),
        "active": [_entry(t, archived=False) for t in store.list_all()],
        "archived": [_entry(t, archived=True) for t in store.list_archived()],
    }


def list_remote_tasks(config: OrchardConfig, peer_name: str) -> dict[str, Any]:
    """Query active and archived tasks on a remote peer over SSH (read-only)."""
    peer = config.resolve_peer(peer_name)
    proc = _run_remote_orchard(peer, ["_transfer-list"], timeout=15.0)
    data = _parse_json_stdout(proc, f"Remote task list on {peer.name!r}")
    active = data.get("active", [])
    archived = data.get("archived", [])
    if not isinstance(active, list) or not isinstance(archived, list):
        raise TransferError(f"Remote task list on {peer.name!r} returned malformed task arrays")
    return {
        "ok": True,
        "peer": peer.name,
        "hostname": str(data.get("hostname", peer.name)),
        "active": active,
        "archived": archived,
    }


def _stop_session_for_flush(task: TaskRecord, *, wait_seconds: float = 2.0) -> None:
    if not tmux_session_exists(task.tmux_session):
        return
    kill_tmux_session(task.tmux_session)
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline and tmux_session_exists(task.tmux_session):
        time.sleep(0.1)


def _snapshot_task_git_refs(
    config: OrchardConfig,
    task: TaskRecord,
    *,
    is_archived: bool,
    transfer_id: str,
    stage_export_refs: bool = False,
) -> tuple[str, str | None, str, str]:
    """Return `(head_sha, wip_sha_or_none, git_log_short, git_status_short)`."""
    repo_cfg = config.repo_config(task.repo)
    main_repo = repo_cfg.path
    wt = Path(task.worktree)

    wip_sha: str | None = None
    git_status = ""
    if not is_archived and wt.exists():
        head_sha = _run_git(wt, ["rev-parse", "HEAD"]).stdout.strip()
        stash_proc = _run_git(wt, ["stash", "create"], check=False)
        if stash_proc.returncode != 0:
            raise TransferError(
                f"Failed to snapshot uncommitted changes in {wt} "
                f"(git stash create exit {stash_proc.returncode}): {stash_proc.stderr.strip()}"
            )
        if stash_proc.stdout.strip():
            wip_sha = stash_proc.stdout.strip()
        status_proc = _run_git(wt, ["status", "--short"], check=False)
        git_status = status_proc.stdout.strip()
        log_proc = _run_git(
            wt, ["log", "--oneline", "-n", "10", f"{repo_cfg.base_ref}..HEAD"], check=False
        )
        git_log = log_proc.stdout.strip()
        if not git_log:
            git_log = _run_git(wt, ["log", "--oneline", "-n", "5"], check=False).stdout.strip()
    else:
        head_proc = _run_git(main_repo, ["rev-parse", f"refs/heads/{task.branch}"])
        head_sha = head_proc.stdout.strip()
        arch_ref = archive_wip_ref_name(config, task.slug)
        arch_proc = _run_git(main_repo, ["rev-parse", "--verify", "--quiet", arch_ref], check=False)
        if arch_proc.returncode == 0 and arch_proc.stdout.strip():
            wip_sha = arch_proc.stdout.strip()
        log_proc = _run_git(
            main_repo,
            ["log", "--oneline", "-n", "10", f"{repo_cfg.base_ref}..{head_sha}"],
            check=False,
        )
        git_log = log_proc.stdout.strip()

    if stage_export_refs:
        _run_git(
            main_repo,
            [
                "update-ref",
                config.transfer_ref(task.slug, transfer_id, "head", export=True),
                head_sha,
            ],
        )
        if wip_sha:
            _run_git(
                main_repo,
                [
                    "update-ref",
                    config.transfer_ref(task.slug, transfer_id, "wip", export=True),
                    wip_sha,
                ],
            )
        else:
            _run_git(
                main_repo,
                [
                    "update-ref",
                    "-d",
                    config.transfer_ref(task.slug, transfer_id, "wip", export=True),
                ],
                check=False,
            )

    return head_sha, wip_sha, git_log, git_status


def _add_directory_to_tar(
    tar: tarfile.TarFile,
    src_dir: Path,
    arc_prefix: str,
) -> None:
    """Recursively add regular files from *src_dir* into *tar* under *arc_prefix*."""
    for root, dirs, files in os.walk(src_dir):
        dirs.sort()
        files.sort()
        root_path = Path(root)
        for fname in files:
            fpath = root_path / fname
            if fpath.is_symlink() or not fpath.is_file():
                continue
            rel = fpath.relative_to(src_dir)
            tar.add(fpath, arcname=f"{arc_prefix}/{rel.as_posix()}", recursive=False)


def _collect_untracked_entries(
    wt: Path,
    max_untracked_bytes: int,
) -> tuple[list[str], list[tuple[str, str]]]:
    """Validate and collect untracked regular files and safe internal relative symlinks."""
    untracked_files: list[str] = []
    untracked_symlinks: list[tuple[str, str]] = []
    untracked_bytes = 0
    wt_root_resolved = wt.resolve()
    for rel in _list_untracked_files(wt):
        fpath = wt / rel
        if fpath.is_symlink():
            raw_link = os.readlink(fpath)
            try:
                resolved = fpath.resolve(strict=False)
                resolved.relative_to(wt_root_resolved)
            except (OSError, ValueError) as exc:
                raise TransferError(
                    f"Untracked symlink {rel!r} points outside the worktree ({raw_link!r}); "
                    "remove or replace it before transferring."
                ) from exc
            rel_target = os.path.relpath(resolved, fpath.parent.resolve())
            untracked_symlinks.append((rel, rel_target))
            continue
        if not fpath.is_file():
            continue
        try:
            size = fpath.stat().st_size
        except OSError as exc:
            raise TransferError(f"Could not stat untracked file {rel!r}: {exc}") from exc
        if max_untracked_bytes > 0 and untracked_bytes + size > max_untracked_bytes:
            limit_mb = max(1, max_untracked_bytes // (1024 * 1024))
            raise TransferError(
                f"Untracked file {rel!r} ({size} bytes) exceeds the {limit_mb} MiB "
                "untracked transfer limit. Commit, .gitignore, or remove it first."
            )
        untracked_files.append(rel)
        untracked_bytes += size
    return untracked_files, untracked_symlinks


def export_task_bundle(
    config: OrchardConfig,
    slug: str,
    *,
    force: bool = False,
    target_agent: str | None = None,
    handoff: bool = False,
    stage_export_refs: bool = False,
    transfer_id: str | None = None,
    max_untracked_bytes: int = DEFAULT_MAX_UNTRACKED_BYTES,
) -> tuple[bytes, dict[str, Any]]:
    """Quiesce a local task and build a portable `.tar.gz` transfer payload.

    Returns `(tar_gz_bytes, manifest_dict)`. Does NOT archive or delete the source task;
    call `finalize_exported_task()` after the target confirms successful import.
    """
    tid = _validate_transfer_id(transfer_id or _new_transfer_id())
    store = TaskStore(config)
    task, is_archived = _resolve_local_task(store, slug)
    _check_not_mid_turn(task, force=force)

    wt = Path(task.worktree)
    wt_resolved = str(wt.resolve()) if wt.exists() else task.worktree
    worktree_candidates = list(dict.fromkeys([task.worktree, wt_resolved]))

    # Validate untracked files & symlinks BEFORE stopping tmux (early fail-fast),
    # then re-scan AFTER stopping tmux so files written while stopping are never missed.
    untracked_files: list[str] = []
    untracked_symlinks: list[tuple[str, str]] = []
    if not is_archived and wt.exists():
        untracked_files, untracked_symlinks = _collect_untracked_entries(wt, max_untracked_bytes)

    has_pending_handoff = bool(task.pending_prompt)

    # Resolve agy conversation ID before stopping tmux (and refresh after stop).
    if (
        not has_pending_handoff
        and task.agent == "agy"
        and not task.conversation_id
        and not is_archived
    ):
        cid = lookup_agy_conversation_id(wt)
        if cid and cid != task.prior_conversation_id:
            task.conversation_id = cid

    if not is_archived:
        _stop_session_for_flush(task)
        if not has_pending_handoff and task.agent == "agy" and not task.conversation_id:
            cid = lookup_agy_conversation_id(wt)
            if cid and cid != task.prior_conversation_id:
                task.conversation_id = cid
        if wt.exists():
            untracked_files, untracked_symlinks = _collect_untracked_entries(
                wt, max_untracked_bytes
            )

    head_sha, wip_sha, git_log, git_status = _snapshot_task_git_refs(
        config,
        task,
        is_archived=is_archived,
        transfer_id=tid,
        stage_export_refs=stage_export_refs,
    )

    warnings: list[str] = []
    effective_agent = target_agent or task.agent
    want_native = (not handoff) and (not has_pending_handoff) and (effective_agent == task.agent)

    # Locate agent conversation artifacts.
    # For archived tasks or tasks with an unstarted pending_prompt, never scan the slot path.
    session_kind = "none"
    session_id = "" if has_pending_handoff else task.conversation_id
    agy_db_src: Path | None = None
    agy_brain_src: Path | None = None
    agy_ann_src: Path | None = None
    claude_jsonl_src: Path | None = None
    codex_jsonl_src: Path | None = None
    codex_rel_path = ""

    if has_pending_handoff:
        pass
    elif task.agent == "agy":
        if session_id:
            safe_cid = _validate_session_id(session_id)
            data_dir = agy_data_dir()
            cand_db = data_dir / "conversations" / f"{safe_cid}.db"
            cand_brain = data_dir / "brain" / safe_cid
            cand_ann = data_dir / "annotations" / f"{safe_cid}.pbtxt"
            if cand_db.is_file():
                session_id = safe_cid
                agy_db_src = cand_db
                if cand_brain.is_dir():
                    agy_brain_src = cand_brain
                if cand_ann.is_file():
                    agy_ann_src = cand_ann
                if want_native:
                    session_kind = "agy"
            else:
                warnings.append(
                    f"agy conversation DB not found for {safe_cid}; falling back to handoff"
                )
        else:
            warnings.append("No agy conversation_id recorded for task; falling back to handoff")
    elif task.agent == "claude":
        found_claude = _find_claude_session_file(
            worktree_candidates,
            session_id,
            allow_worktree_scan=not is_archived,
            exclude_id=task.prior_conversation_id,
            min_mtime=max(0.0, task.created_at - 5.0) if task.created_at > 0.0 else 0.0,
        )
        if found_claude is not None:
            session_id = _validate_session_id(found_claude[0])
            claude_jsonl_src = found_claude[1]
            if want_native:
                session_kind = "claude"
        else:
            if is_archived and not session_id:
                warnings.append(
                    "Archived Claude task has no saved session ID; falling back to handoff"
                )
            else:
                warnings.append("Claude session JSONL not found; falling back to handoff")
    elif task.agent == "codex":
        found_codex = _find_codex_session_file(
            worktree_candidates,
            session_id,
            allow_worktree_scan=not is_archived,
            exclude_id=task.prior_conversation_id,
            min_mtime=max(0.0, task.created_at - 5.0) if task.created_at > 0.0 else 0.0,
        )
        if found_codex is not None:
            session_id = _validate_session_id(found_codex[0])
            codex_jsonl_src = found_codex[1]
            codex_rel_path = found_codex[2]
            if want_native:
                session_kind = "codex"
        else:
            if is_archived and not session_id:
                warnings.append(
                    "Archived Codex task has no saved session ID; falling back to handoff"
                )
            else:
                warnings.append("Codex rollout JSONL not found; falling back to handoff")

    transcript_excerpt = _extract_transcript_excerpt(
        task.agent,
        agy_brain_dir=agy_brain_src,
        jsonl_file=claude_jsonl_src or codex_jsonl_src,
    )

    repo_cfg = config.repo_config(task.repo)
    manifest: dict[str, Any] = {
        "version": TRANSFER_FORMAT_VERSION,
        "transfer_id": tid,
        "source_hostname": socket.gethostname(),
        "source_platform": sys.platform,
        "source_repo_path": str(repo_cfg.path),
        "source_worktree": task.worktree,
        "source_worktree_resolved": wt_resolved,
        "is_archived": is_archived,
        "head_sha": head_sha,
        "wip_sha": wip_sha or "",
        "head_ref": (
            config.transfer_ref(task.slug, tid, "head", export=True) if stage_export_refs else ""
        ),
        "wip_ref": (
            config.transfer_ref(task.slug, tid, "wip", export=True)
            if (stage_export_refs and wip_sha)
            else ""
        ),
        "task": task.to_dict(),
        "session": {
            "kind": session_kind,
            "agent": task.agent,
            "conversation_id": session_id if session_kind != "none" else "",
            "codex_rel_path": codex_rel_path if session_kind == "codex" else "",
            "has_agy_brain": agy_brain_src is not None and session_kind == "agy",
            "has_agy_annotations": agy_ann_src is not None and session_kind == "agy",
        },
        "handoff": {
            "git_log": git_log,
            "git_status": git_status,
            "transcript_excerpt": transcript_excerpt,
        },
        "untracked_files": untracked_files,
        "untracked_symlinks": [rel for rel, _ in untracked_symlinks],
        "warnings": warnings,
    }

    buf = io.BytesIO()
    with tempfile.TemporaryDirectory(prefix="orchard-transfer-export-") as tmpdir:
        tmp_path = Path(tmpdir)
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            manifest_bytes = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")
            m_info = tarfile.TarInfo("manifest.json")
            m_info.size = len(manifest_bytes)
            m_info.mtime = int(time.time())
            tar.addfile(m_info, io.BytesIO(manifest_bytes))

            for rel in untracked_files:
                tar.add(wt / rel, arcname=f"untracked/{rel}", recursive=False)

            for rel, link_target in untracked_symlinks:
                s_info = tarfile.TarInfo(f"untracked/{rel}")
                s_info.type = tarfile.SYMTYPE
                s_info.linkname = link_target
                s_info.mtime = int(time.time())
                tar.addfile(s_info)

            if session_kind == "agy" and agy_db_src is not None:
                snap_db = tmp_path / f"{session_id}.db"
                _snapshot_sqlite_db(agy_db_src, snap_db)
                tar.add(snap_db, arcname=f"session/agy/{session_id}.db", recursive=False)
                if agy_brain_src is not None:
                    _add_directory_to_tar(tar, agy_brain_src, f"session/agy/brain/{session_id}")
                if agy_ann_src is not None:
                    tar.add(
                        agy_ann_src,
                        arcname=f"session/agy/annotations/{session_id}.pbtxt",
                        recursive=False,
                    )
            elif session_kind == "claude" and claude_jsonl_src is not None:
                tar.add(
                    claude_jsonl_src,
                    arcname=f"session/claude/{session_id}.jsonl",
                    recursive=False,
                )
            elif session_kind == "codex" and codex_jsonl_src is not None:
                tar.add(
                    codex_jsonl_src,
                    arcname=f"session/codex/{codex_rel_path}",
                    recursive=False,
                )

    return buf.getvalue(), manifest


def read_bundle_manifest(bundle_bytes: bytes) -> dict[str, Any]:
    """Read `manifest.json` from a transfer `.tar.gz` archive."""
    try:
        with tarfile.open(fileobj=io.BytesIO(bundle_bytes), mode="r:gz") as tar:
            member = tar.getmember("manifest.json")
            extracted = tar.extractfile(member)
            if extracted is None:
                raise TransferError("Bundle manifest.json is empty")
            data = json.loads(extracted.read().decode("utf-8"))
    except (tarfile.TarError, KeyError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise TransferError(f"Invalid transfer bundle: {exc}") from exc
    if not isinstance(data, dict) or "task" not in data:
        raise TransferError("Malformed transfer bundle manifest")
    return data


def _safe_extract_member(
    tar: tarfile.TarFile,
    member: tarfile.TarInfo,
    dest_root: Path,
    rel_subpath: str,
    *,
    allow_symlinks: bool = False,
) -> Path | None:
    """Safely extract a single regular-file (or safe relative symlink) tar member."""
    if member.isdir():
        return None
    if not member.isfile() and not (allow_symlinks and member.issym()):
        raise TransferError(f"Unsupported tar member type for {member.name!r}")

    rel_parts = Path(rel_subpath).parts
    if not rel_parts or any(part in ("", ".", "..") for part in rel_parts):
        raise TransferError(f"Unsafe tar member path: {member.name!r}")
    if Path(rel_subpath).is_absolute():
        raise TransferError(f"Absolute tar member path: {member.name!r}")

    dest_root_resolved = dest_root.resolve()
    target = (dest_root_resolved / rel_subpath).resolve(strict=False)
    try:
        target.relative_to(dest_root_resolved)
    except ValueError as exc:
        raise TransferError(f"Tar member escapes destination root: {member.name!r}") from exc

    # Ensure no intermediate parent directory inside dest_root is a symlink escaping dest_root.
    cur = dest_root_resolved
    for part in rel_parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            raise TransferError(f"Tar member traverses symlink parent: {member.name!r}")

    if member.issym():
        linkname = member.linkname
        if not linkname or Path(linkname).is_absolute():
            raise TransferError(f"Unsafe symlink target in tar member: {member.name!r}")
        link_resolved = (target.parent / linkname).resolve(strict=False)
        try:
            link_resolved.relative_to(dest_root_resolved)
        except ValueError as exc:
            raise TransferError(
                f"Symlink tar member escapes destination root: {member.name!r} -> {linkname!r}"
            ) from exc
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() or target.is_symlink():
            target.unlink()
        os.symlink(linkname, target)
        return target

    target.parent.mkdir(parents=True, exist_ok=True)
    src = tar.extractfile(member)
    if src is None:
        return None
    with src, target.open("wb") as dst:
        shutil.copyfileobj(src, dst)
    mode = member.mode & 0o777
    if mode:
        try:
            target.chmod(mode)
        except OSError:
            pass
    return target


def _cleanup_staging_refs(
    config: OrchardConfig, main_repo: Path, target_slug: str, transfer_id: str
) -> None:
    _run_git(
        main_repo,
        ["update-ref", "-d", config.transfer_ref(target_slug, transfer_id, "head")],
        check=False,
    )
    _run_git(
        main_repo,
        ["update-ref", "-d", config.transfer_ref(target_slug, transfer_id, "wip")],
        check=False,
    )


def import_task_bundle(
    config: OrchardConfig,
    bundle_bytes: bytes,
    *,
    peer_name: str = "",
    direction: str = "push",
    target_slug_override: str | None = None,
    target_branch_override: str | None = None,
    target_agent_override: str | None = None,
    handoff: bool = False,
    force: bool = False,
    start_session: bool = True,
) -> TransferResult:
    """Import a transfer bundle into this machine's orchard instance.

    Expects git commits to already be staged at
    `refs/orchard/<context>/transfer/<target_slug>/<transfer_id>/head`
    (and optionally `.../wip`) matching the SHAs declared in `manifest.json`.
    """
    manifest = read_bundle_manifest(bundle_bytes)
    transfer_id = _validate_transfer_id(str(manifest.get("transfer_id", "")))
    expected_head_sha = str(manifest.get("head_sha", "")).strip()
    expected_wip_sha = str(manifest.get("wip_sha", "")).strip()
    if not expected_head_sha:
        raise TransferError("Transfer bundle manifest is missing head_sha")

    src_task = TaskRecord.from_dict(manifest["task"])
    target_slug = sanitize_slug(target_slug_override or src_task.slug)
    target_branch = (target_branch_override or src_task.branch).strip()
    if not target_branch:
        target_branch = f"{config.defaults.branch_prefix}/{target_slug}"
    target_agent = target_agent_override or src_task.agent

    preflight_target(
        config,
        slug=target_slug,
        repo=src_task.repo,
        agent=target_agent,
        branch=target_branch,
        force=force,
    )

    repo_cfg = config.repo_config(src_task.repo)
    main_repo = repo_cfg.path
    store = TaskStore(config)
    warnings: list[str] = list(manifest.get("warnings", []))

    head_ref = config.transfer_ref(target_slug, transfer_id, "head")
    wip_ref = config.transfer_ref(target_slug, transfer_id, "wip")
    head_check = _run_git(main_repo, ["rev-parse", "--verify", "--quiet", head_ref], check=False)
    if head_check.returncode != 0 or not head_check.stdout.strip():
        raise TransferError(
            f"Missing staged git head ref {head_ref!r} in {main_repo}; git transfer failed."
        )
    head_sha = head_check.stdout.strip()
    if head_sha != expected_head_sha:
        raise TransferError(
            f"Staged head SHA ({head_sha[:8]}) does not match bundle manifest "
            f"({expected_head_sha[:8]})."
        )

    wip_sha = ""
    if expected_wip_sha:
        wip_check = _run_git(main_repo, ["rev-parse", "--verify", "--quiet", wip_ref], check=False)
        if wip_check.returncode != 0 or not wip_check.stdout.strip():
            raise TransferError(
                f"Bundle declares uncommitted WIP ({expected_wip_sha[:8]}), "
                f"but staged WIP ref {wip_ref!r} is missing."
            )
        wip_sha = wip_check.stdout.strip()
        if wip_sha != expected_wip_sha:
            raise TransferError(
                f"Staged WIP SHA ({wip_sha[:8]}) does not match bundle manifest "
                f"({expected_wip_sha[:8]})."
            )

    # Record existing branch tip & stale archive so we can roll back cleanly on any error
    # and only drop the stale archive AFTER the replacement task is saved.
    prev_branch_sha = _branch_exists(main_repo, target_branch)
    stale_archived = store.get_archived(target_slug)

    wt_path: Path | None = None
    spawned_session = ""
    branch_updated = False
    # Track overwritten destination session files so rollback restores them losslessly.
    session_backups: list[tuple[Path, Path | None]] = []
    rollback_tmpdir = tempfile.TemporaryDirectory(prefix="orchard-transfer-backup-")
    backup_root = Path(rollback_tmpdir.name)

    def _backup_existing_file(dst_file: Path) -> None:
        if dst_file.exists():
            bpath = backup_root / f"bak-{len(session_backups)}-{dst_file.name}"
            shutil.copy2(dst_file, bpath)
            session_backups.append((dst_file, bpath))
        else:
            session_backups.append((dst_file, None))

    try:
        # Point refs/heads/<target_branch> at the transferred commit SHA.
        _run_git(main_repo, ["update-ref", f"refs/heads/{target_branch}", head_sha])
        branch_updated = True
        wt_path, branch = create_ephemeral_worktree(
            config,
            target_slug,
            repo=src_task.repo,
            branch=target_branch,
        )

        restored_wip = False
        if wip_sha:
            applied = _run_git(wt_path, ["stash", "apply", wip_sha], check=False)
            if applied.returncode == 0:
                restored_wip = True
            else:
                raise TransferError(
                    f"Could not apply uncommitted WIP stash {wip_sha[:8]} cleanly: "
                    f"{applied.stderr.strip()}"
                )

        # Extract untracked files & agent session payload from the bundle.
        untracked_count = 0
        session_info = manifest.get("session", {})
        src_session_kind = str(session_info.get("kind", "none"))
        raw_src_cid = str(session_info.get("conversation_id", ""))
        src_cid = _validate_session_id(raw_src_cid) if raw_src_cid else ""
        src_worktrees = list(
            dict.fromkeys(
                [
                    str(manifest.get("source_worktree", "")),
                    str(manifest.get("source_worktree_resolved", "")),
                ]
            )
        )
        want_native = (
            (not handoff) and (not src_task.pending_prompt) and (target_agent == src_task.agent)
        )

        conversation_mode = "fresh"
        imported_cid = ""

        with tempfile.TemporaryDirectory(prefix="orchard-transfer-import-") as tmpdir:
            tmp_path = Path(tmpdir)
            session_stage_root = tmp_path / "session"
            with tarfile.open(fileobj=io.BytesIO(bundle_bytes), mode="r:gz") as tar:
                for member in tar.getmembers():
                    if member.name.startswith("untracked/"):
                        rel = member.name[len("untracked/") :]
                        extracted = _safe_extract_member(
                            tar, member, wt_path, rel, allow_symlinks=True
                        )
                        if extracted is not None:
                            untracked_count += 1
                    elif want_native and member.name.startswith("session/"):
                        rel = member.name[len("session/") :]
                        _safe_extract_member(
                            tar, member, session_stage_root, rel, allow_symlinks=False
                        )

            if want_native and src_session_kind == "agy" and src_cid:
                staged_agy = session_stage_root / "agy"
                staged_db = _ensure_under_dir(
                    staged_agy / f"{src_cid}.db", staged_agy, "staged agy DB"
                )
                if staged_db.is_file():
                    dst_agy = agy_data_dir()
                    dst_conv_dir = dst_agy / "conversations"
                    dst_conv_dir.mkdir(parents=True, exist_ok=True)
                    dst_db = _ensure_under_dir(
                        dst_conv_dir / f"{src_cid}.db", dst_conv_dir, "destination agy DB"
                    )
                    # Back up any existing files before replacing (for lossless rollback).
                    for suffix in ("", "-wal", "-shm"):
                        stale = _ensure_under_dir(
                            Path(f"{dst_db}{suffix}"), dst_conv_dir, "stale agy DB"
                        )
                        _backup_existing_file(stale)
                        if stale.exists():
                            stale.unlink()
                    shutil.copy2(staged_db, dst_db)
                    try:
                        dst_db.chmod(0o600)
                    except OSError:
                        pass
                    rewrite_agy_conversation_workspace(dst_db, src_worktrees, wt_path)

                    staged_brain = _ensure_under_dir(
                        staged_agy / "brain" / src_cid, staged_agy, "staged agy brain"
                    )
                    if staged_brain.is_dir():
                        dst_brain_root = dst_agy / "brain"
                        dst_brain_root.mkdir(parents=True, exist_ok=True)
                        dst_brain = _ensure_under_dir(
                            dst_brain_root / src_cid, dst_brain_root, "destination agy brain"
                        )
                        shutil.copytree(staged_brain, dst_brain, dirs_exist_ok=True)

                    staged_ann = _ensure_under_dir(
                        staged_agy / "annotations" / f"{src_cid}.pbtxt",
                        staged_agy,
                        "staged agy annotation",
                    )
                    if staged_ann.is_file():
                        dst_ann_root = dst_agy / "annotations"
                        dst_ann_root.mkdir(parents=True, exist_ok=True)
                        dst_ann = _ensure_under_dir(
                            dst_ann_root / f"{src_cid}.pbtxt",
                            dst_ann_root,
                            "destination agy annotation",
                        )
                        _backup_existing_file(dst_ann)
                        shutil.copy2(staged_ann, dst_ann)

                    conversation_mode = "agy_native"
                    imported_cid = src_cid

            elif want_native and src_session_kind == "claude" and src_cid:
                staged_claude = session_stage_root / "claude"
                staged_jsonl = _ensure_under_dir(
                    staged_claude / f"{src_cid}.jsonl", staged_claude, "staged Claude JSONL"
                )
                if staged_jsonl.is_file():
                    dst_dir = (
                        claude_data_dir()
                        / "projects"
                        / encode_claude_project_dir(str(wt_path.resolve()))
                    )
                    dst_dir.mkdir(parents=True, exist_ok=True)
                    dst_jsonl = _ensure_under_dir(
                        dst_dir / f"{src_cid}.jsonl", dst_dir, "destination Claude JSONL"
                    )
                    _backup_existing_file(dst_jsonl)
                    rewrite_claude_jsonl_cwd(staged_jsonl, dst_jsonl, src_worktrees, wt_path)
                    conversation_mode = "claude_native"
                    imported_cid = src_cid

            elif want_native and src_session_kind == "codex" and src_cid:
                codex_rel_raw = str(session_info.get("codex_rel_path", ""))
                if codex_rel_raw:
                    codex_rel = _validate_codex_rel_path(codex_rel_raw)
                    staged_codex = session_stage_root / "codex"
                    staged_jsonl = _ensure_under_dir(
                        staged_codex / codex_rel, staged_codex, "staged Codex JSONL"
                    )
                    if staged_jsonl.is_file():
                        dst_sessions = codex_data_dir() / "sessions"
                        dst_sessions.mkdir(parents=True, exist_ok=True)
                        dst_jsonl = _ensure_under_dir(
                            dst_sessions / codex_rel, dst_sessions, "destination Codex JSONL"
                        )
                        _backup_existing_file(dst_jsonl)
                        rewrite_codex_jsonl_cwd(staged_jsonl, dst_jsonl, src_worktrees, wt_path)
                        conversation_mode = "codex_native"
                        imported_cid = src_cid

        resume_native = conversation_mode in ("agy_native", "claude_native", "codex_native")
        spawn_prompt = src_task.prompt
        if not resume_native:
            if src_task.pending_prompt:
                # Preserve an unstarted handoff summary across chained transfers.
                spawn_prompt = src_task.pending_prompt
            else:
                handoff_info = manifest.get("handoff", {})
                spawn_prompt = _build_handoff_prompt(
                    src_task,
                    source_host=str(manifest.get("source_hostname", peer_name or "remote")),
                    git_log=str(handoff_info.get("git_log", "")),
                    git_status=str(handoff_info.get("git_status", "")),
                    transcript_excerpt=str(handoff_info.get("transcript_excerpt", "")),
                )
            conversation_mode = "handoff"

        prior_cid = lookup_prior_conversation_id(target_agent, wt_path) if not resume_native else ""

        if start_session:
            spawned_session = spawn_agent_tmux(
                config,
                slug=target_slug,
                agent=target_agent,
                branch=branch,
                worktree=wt_path,
                repo=src_task.repo,
                prompt="" if resume_native else spawn_prompt,
                resume=resume_native,
                conversation_id=imported_cid if resume_native else "",
            )

        src_label = peer_name or str(manifest.get("source_hostname", "remote"))
        record = TaskRecord(
            slug=target_slug,
            agent=target_agent,
            branch=branch,
            worktree=str(wt_path),
            tmux_session=spawned_session or tmux_session_name(config, target_slug),
            prompt=src_task.prompt,
            repo=src_task.repo,
            status=STATUS_RUNNING if start_session else STATUS_STOPPED,
            message=f"Transferred from {src_label}",
            created_at=src_task.created_at,
            conversation_id=imported_cid if resume_native else "",
            prior_conversation_id=prior_cid,
            pending_prompt="" if (start_session or resume_native) else spawn_prompt,
        )
        store.save(record)

        # Only remove the stale archive after the replacement task has been saved cleanly.
        if stale_archived is not None:
            delete_archive_wip_ref(config, target_slug, repo=stale_archived.repo)
            store.delete_archived(target_slug)

        return TransferResult(
            slug=src_task.slug,
            target_slug=target_slug,
            peer=src_label,
            direction=direction,
            agent=target_agent,
            repo=src_task.repo,
            branch=branch,
            worktree=str(wt_path),
            tmux_session=record.tmux_session,
            restored_wip=restored_wip,
            untracked_count=untracked_count,
            conversation_mode=conversation_mode,
            conversation_id=record.conversation_id,
            started=start_session,
            warnings=warnings,
        )
    except Exception:
        if spawned_session:
            try:
                kill_tmux_session(spawned_session)
            except Exception:
                pass
        for dst_file, backup_file in reversed(session_backups):
            try:
                if backup_file is not None and backup_file.exists():
                    dst_file.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(backup_file, dst_file)
                elif dst_file.exists():
                    dst_file.unlink()
            except OSError:
                pass
        if wt_path is not None and wt_path.exists():
            try:
                remove_ephemeral_worktree(
                    config, wt_path, repo=src_task.repo, branch=None, slug=target_slug, force=True
                )
            except Exception:
                pass
        if branch_updated:
            if prev_branch_sha:
                _run_git(
                    main_repo,
                    ["update-ref", f"refs/heads/{target_branch}", prev_branch_sha],
                    check=False,
                )
            else:
                _run_git(
                    main_repo,
                    ["update-ref", "-d", f"refs/heads/{target_branch}"],
                    check=False,
                )
        raise
    finally:
        rollback_tmpdir.cleanup()
        _cleanup_staging_refs(config, main_repo, target_slug, transfer_id)


def finalize_exported_task(
    config: OrchardConfig,
    slug: str,
    *,
    to_label: str,
    transfer_id: str = "",
    keep_source: bool = False,
    purge_source: bool = False,
    cleanup_only: bool = False,
) -> dict[str, Any]:
    """Clean up temporary export git refs and archive/purge the source task after transfer."""
    store = TaskStore(config)
    broker = PoolBroker(config)
    task, is_archived = _resolve_local_task(store, slug)
    main_repo = config.repo_config(task.repo).path

    if transfer_id:
        clean_tid = _validate_transfer_id(transfer_id)
        _run_git(
            main_repo,
            ["update-ref", "-d", config.transfer_ref(slug, clean_tid, "head", export=True)],
            check=False,
        )
        _run_git(
            main_repo,
            ["update-ref", "-d", config.transfer_ref(slug, clean_tid, "wip", export=True)],
            check=False,
        )

    if cleanup_only:
        return {
            "ok": True,
            "slug": slug,
            "source_archived": False,
            "source_purged": False,
        }

    archived_flag = False
    purged_flag = False
    if purge_source:
        if is_archived:
            purge_archived_task(config, store, task)
        else:
            purge_active_task(config, store, broker, task, force=True, keep_branch=False)
        purged_flag = True
    elif not keep_source:
        if is_archived:
            task.message = f"{_TRANSFERRED_PREFIX}{to_label}"
            store.archive(task)
        else:
            archived_rec, _ = archive_task(config, store, broker, task, force=True)
            archived_rec.message = f"{_TRANSFERRED_PREFIX}{to_label}"
            store.archive(archived_rec)
        archived_flag = True

    return {
        "ok": True,
        "slug": slug,
        "source_archived": archived_flag,
        "source_purged": purged_flag,
    }


# ---------------------------------------------------------------------------
# High-level push & pull orchestrators
# ---------------------------------------------------------------------------


def push_task_to_peer(
    config: OrchardConfig,
    slug: str,
    peer_name: str,
    *,
    target_slug: str | None = None,
    target_branch: str | None = None,
    target_agent: str | None = None,
    handoff: bool = False,
    force: bool = False,
    force_stop: bool = False,
    force_replace: bool = False,
    keep_source: bool = False,
    purge_source: bool = False,
    start_session: bool = True,
) -> TransferResult:
    """Push a local task to a remote peer over SSH and resume it there."""
    stop_source = force or force_stop
    replace_target = force or force_replace
    peer = config.resolve_peer(peer_name)
    store = TaskStore(config)
    task, _ = _resolve_local_task(store, slug)
    _check_not_mid_turn(task, force=stop_source)

    dst_slug = sanitize_slug(target_slug or task.slug)
    dst_branch = (
        target_branch or task.branch
    ).strip() or f"{config.defaults.branch_prefix}/{dst_slug}"
    dst_agent = target_agent or task.agent
    transfer_id = _new_transfer_id()

    # 1. Preflight remote peer BEFORE stopping local session or pushing git objects.
    preflight_args = [
        "_transfer-preflight",
        "--slug",
        dst_slug,
        "--repo",
        task.repo,
        "--agent",
        dst_agent,
        "--branch",
        dst_branch,
    ]
    if replace_target:
        preflight_args.append("--force")
    pre_proc = _run_remote_orchard(peer, preflight_args, timeout=30.0)
    pre_data = _parse_json_stdout(pre_proc, f"Remote preflight on {peer.name!r}")
    remote_repo_path = str(pre_data["repo_path"])

    # 2. Export local task bundle (validates untracked files, then stops tmux to flush agent DB).
    bundle_bytes, manifest = export_task_bundle(
        config,
        slug,
        force=stop_source,
        target_agent=dst_agent,
        handoff=handoff,
        stage_export_refs=False,
        transfer_id=transfer_id,
    )

    # 3. Push git commits + WIP ref directly over SSH to unique per-transfer staging refs.
    main_repo = config.repo_config(task.repo).path
    remote_url = _remote_git_url(peer.ssh_host, remote_repo_path)
    head_sha = str(manifest["head_sha"])
    wip_sha = str(manifest.get("wip_sha", ""))
    remote_ctx = str(pre_data.get("context", "")).strip()
    if remote_ctx and remote_ctx != config.context:
        remote_head_ref = f"refs/orchard/{remote_ctx}/transfer/{dst_slug}/{transfer_id}/head"
        remote_wip_ref = f"refs/orchard/{remote_ctx}/transfer/{dst_slug}/{transfer_id}/wip"
    else:
        remote_head_ref = config.transfer_ref(dst_slug, transfer_id, "head")
        remote_wip_ref = config.transfer_ref(dst_slug, transfer_id, "wip")
    refspecs = [f"{head_sha}:{remote_head_ref}"]
    if wip_sha:
        refspecs.append(f"{wip_sha}:{remote_wip_ref}")
    _run_git(main_repo, ["push", "--no-verify", "--force", remote_url, *refspecs])

    # 4. Stream tar.gz bundle into remote `orchard _transfer-import`.
    import_args = [
        "_transfer-import",
        "--peer-name",
        socket.gethostname(),
        "--direction",
        "push",
        "--slug",
        dst_slug,
        "--branch",
        dst_branch,
        "--agent",
        dst_agent,
    ]
    if handoff:
        import_args.append("--handoff")
    if replace_target:
        import_args.append("--force")
    if not start_session:
        import_args.append("--no-start")

    imp_proc = _run_remote_orchard(peer, import_args, stdin_bytes=bundle_bytes, timeout=180.0)
    imp_data = _parse_json_stdout(imp_proc, f"Remote import on {peer.name!r}")

    # 5. Finalize local source task ONLY after remote import succeeded.
    fin = finalize_exported_task(
        config,
        slug,
        to_label=peer.name,
        transfer_id=transfer_id,
        keep_source=keep_source,
        purge_source=purge_source,
    )

    return TransferResult(
        slug=str(imp_data["slug"]),
        target_slug=str(imp_data["target_slug"]),
        peer=peer.name,
        direction="push",
        agent=str(imp_data["agent"]),
        repo=str(imp_data["repo"]),
        branch=str(imp_data["branch"]),
        worktree=str(imp_data["worktree"]),
        tmux_session=str(imp_data["tmux_session"]),
        restored_wip=bool(imp_data.get("restored_wip", False)),
        untracked_count=int(imp_data.get("untracked_count", 0)),
        conversation_mode=str(imp_data.get("conversation_mode", "fresh")),
        conversation_id=str(imp_data.get("conversation_id", "")),
        source_archived=bool(fin["source_archived"]),
        source_purged=bool(fin["source_purged"]),
        started=bool(imp_data.get("started", start_session)),
        warnings=[str(w) for w in imp_data.get("warnings", [])],
    )


def pull_task_from_peer(
    config: OrchardConfig,
    slug: str,
    peer_name: str,
    *,
    target_slug: str | None = None,
    target_branch: str | None = None,
    target_agent: str | None = None,
    handoff: bool = False,
    force: bool = False,
    force_stop: bool = False,
    force_replace: bool = False,
    keep_source: bool = False,
    purge_source: bool = False,
    start_session: bool = True,
) -> TransferResult:
    """Pull a task from a remote peer over SSH and resume it locally."""
    stop_source = force or force_stop
    replace_target = force or force_replace
    peer = config.resolve_peer(peer_name)

    # 1. Read-only inspect on remote peer BEFORE stopping its tmux session.
    insp_proc = _run_remote_orchard(peer, ["_transfer-inspect", "--slug", slug], timeout=30.0)
    insp_data = _parse_json_stdout(insp_proc, f"Remote inspect on {peer.name!r}")
    if insp_data.get("is_active_turn") and not stop_source:
        raise TransferError(
            f"Task {slug!r} on {peer.name!r} is actively executing a turn "
            f"({insp_data.get('pane_state', 'active')}). "
            "Wait for it to become idle or pass `--force` to stop and transfer anyway."
        )

    src_repo = str(insp_data["repo"])
    src_agent = str(insp_data["agent"])
    src_branch = str(insp_data["branch"])
    dst_slug = sanitize_slug(target_slug or str(insp_data["slug"]))
    dst_branch = (
        target_branch or src_branch
    ).strip() or f"{config.defaults.branch_prefix}/{dst_slug}"
    dst_agent = target_agent or src_agent

    # 2. Full local preflight BEFORE touching/stopping the remote agent!
    preflight_target(
        config,
        slug=dst_slug,
        repo=src_repo,
        agent=dst_agent,
        branch=dst_branch,
        force=replace_target,
    )

    # 3. Request export bundle from remote peer with a unique transfer_id.
    transfer_id = _new_transfer_id()
    export_args = [
        "_transfer-export",
        "--slug",
        slug,
        "--stage-refs",
        "--transfer-id",
        transfer_id,
    ]
    if stop_source:
        export_args.append("--force")
    if target_agent:
        export_args.extend(["--agent", target_agent])
    if handoff:
        export_args.append("--handoff")

    exp_proc = _run_remote_orchard(peer, export_args, timeout=180.0)
    if exp_proc.returncode != 0:
        err = (
            exp_proc.stderr.decode("utf-8", errors="replace").strip()
            or f"exit {exp_proc.returncode}"
        )
        raise TransferError(f"Remote export from {peer.name!r} failed: {err}")
    bundle_bytes = exp_proc.stdout
    manifest = read_bundle_manifest(bundle_bytes)
    src_task = TaskRecord.from_dict(manifest["task"])
    manifest_tid = _validate_transfer_id(str(manifest.get("transfer_id", transfer_id)))

    try:
        # 4. Fetch staged git refs from remote repo into matching local staging refs.
        main_repo = config.repo_config(src_task.repo).path
        remote_url = _remote_git_url(peer.ssh_host, str(manifest["source_repo_path"]))
        head_ref = str(manifest["head_ref"])
        wip_ref = str(manifest.get("wip_ref", ""))
        refspecs = [f"+{head_ref}:{config.transfer_ref(dst_slug, manifest_tid, 'head')}"]
        if wip_ref:
            refspecs.append(f"+{wip_ref}:{config.transfer_ref(dst_slug, manifest_tid, 'wip')}")
        _run_git(main_repo, ["fetch", "--no-tags", remote_url, *refspecs])

        # 5. Import bundle locally.
        result = import_task_bundle(
            config,
            bundle_bytes,
            peer_name=peer.name,
            direction="pull",
            target_slug_override=dst_slug,
            target_branch_override=dst_branch,
            target_agent_override=dst_agent,
            handoff=handoff,
            force=replace_target,
            start_session=start_session,
        )
    except Exception:
        # Best-effort cleanup of staged export refs on remote peer without archiving source.
        try:
            _run_remote_orchard(
                peer,
                [
                    "_transfer-finalize",
                    "--slug",
                    slug,
                    "--to",
                    socket.gethostname(),
                    "--transfer-id",
                    manifest_tid,
                    "--cleanup-only",
                ],
                timeout=30.0,
            )
        except Exception:
            pass
        raise

    # 6. Finalize source task on remote peer.
    fin_args = [
        "_transfer-finalize",
        "--slug",
        slug,
        "--to",
        socket.gethostname(),
        "--transfer-id",
        manifest_tid,
    ]
    if keep_source:
        fin_args.append("--keep-source")
    if purge_source:
        fin_args.append("--purge-source")
    fin_proc = _run_remote_orchard(peer, fin_args, timeout=60.0)
    try:
        fin_data = _parse_json_stdout(fin_proc, f"Remote finalize on {peer.name!r}")
        result.source_archived = bool(fin_data.get("source_archived", False))
        result.source_purged = bool(fin_data.get("source_purged", False))
    except TransferError as exc:
        result.warnings.append(
            f"Task imported locally, but failed to finalize source on {peer.name!r}: {exc}"
        )

    return result
