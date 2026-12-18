"""Task metadata and attention-state persistence."""

from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from orchard.config import OrchardConfig

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[Path, threading.RLock] = {}
_THREAD_LOCK_STATE = threading.local()

STATUS_RUNNING = "running"
STATUS_MONITORING = "monitoring"
STATUS_NEEDS_INPUT = "needs_input"
STATUS_READY_FOR_VISUAL = "ready_for_visual"
STATUS_READY_FOR_REVIEW = "ready_for_review"
STATUS_BLOCKED = "blocked"
STATUS_DONE = "done"
STATUS_STOPPED = "stopped"

VALID_STATUSES = (
    STATUS_RUNNING,
    STATUS_MONITORING,
    STATUS_NEEDS_INPUT,
    STATUS_READY_FOR_VISUAL,
    STATUS_READY_FOR_REVIEW,
    STATUS_BLOCKED,
    STATUS_DONE,
    STATUS_STOPPED,
)

ATTENTION_STATUSES = (
    STATUS_NEEDS_INPUT,
    STATUS_BLOCKED,
    STATUS_READY_FOR_VISUAL,
    STATUS_READY_FOR_REVIEW,
)

STATUS_PRIORITY = {
    STATUS_NEEDS_INPUT: 0,
    STATUS_BLOCKED: 1,
    STATUS_READY_FOR_VISUAL: 2,
    STATUS_READY_FOR_REVIEW: 3,
    STATUS_RUNNING: 4,
    STATUS_MONITORING: 5,
    STATUS_DONE: 6,
    STATUS_STOPPED: 7,
}

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def sanitize_slug(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9._-]+", "-", raw.strip().lower()).strip("-.")
    if not slug or not SLUG_RE.match(slug):
        raise ValueError(
            f"Invalid task slug {raw!r}; use lowercase letters, digits, hyphens, dots, underscores."
        )
    return slug


def filter_tasks(tasks: list[TaskRecord], query: str) -> list[TaskRecord]:
    """Case-insensitive substring filter across slug, repo, prompt, message, and branch."""
    terms = [t for t in query.strip().lower().split() if t]
    if not terms:
        return list(tasks)
    out: list[TaskRecord] = []
    for task in tasks:
        haystack = f"{task.slug} {task.repo} {task.prompt} {task.message} {task.branch}".lower()
        if all(term in haystack for term in terms):
            out.append(task)
    return out


@dataclass
class TaskRecord:
    slug: str
    agent: str
    branch: str
    worktree: str
    tmux_session: str
    prompt: str
    repo: str = ""
    status: str = STATUS_RUNNING
    message: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0
    conversation_id: str = ""
    prior_conversation_id: str = ""
    pending_prompt: str = ""
    archived_at: float = 0.0
    source: str = ""
    dedup_key: str = ""
    auto_cleanup_on_done: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TaskRecord:
        return cls(
            slug=str(data["slug"]),
            agent=str(data["agent"]),
            branch=str(data["branch"]),
            worktree=str(data["worktree"]),
            tmux_session=str(data["tmux_session"]),
            prompt=str(data.get("prompt", "")),
            repo=str(data.get("repo", "")),
            status=str(data.get("status", STATUS_RUNNING)),
            message=str(data.get("message", "")),
            created_at=float(data.get("created_at", 0.0)),
            updated_at=float(data.get("updated_at", 0.0)),
            conversation_id=str(data.get("conversation_id", "")),
            prior_conversation_id=str(data.get("prior_conversation_id", "")),
            pending_prompt=str(data.get("pending_prompt", "")),
            archived_at=float(data.get("archived_at", 0.0)),
            source=str(data.get("source", "")),
            dedup_key=str(data.get("dedup_key", "")),
            auto_cleanup_on_done=str(data.get("auto_cleanup_on_done", "")),
        )

    @property
    def needs_attention(self) -> bool:
        return self.status in ATTENTION_STATUSES


class TaskStore:
    def __init__(self, config: OrchardConfig) -> None:
        self.dir = config.paths.tasks_dir
        self.archive_dir = config.paths.archive_dir

    def _path(self, slug: str) -> Path:
        return self.dir / f"{slug}.json"

    def _archive_path(self, slug: str) -> Path:
        return self.archive_dir / f"{slug}.json"

    @contextmanager
    def _lock(self) -> Iterator[None]:
        """Cross-thread and cross-process re-entrant lock protecting task state mutations."""
        self.dir.mkdir(parents=True, exist_ok=True)
        lock_path = (self.dir / ".tasks.lock").resolve()
        with _THREAD_LOCKS_GUARD:
            tlock = _THREAD_LOCKS.setdefault(lock_path, threading.RLock())
        with tlock:
            held: dict[Path, int] | None = getattr(_THREAD_LOCK_STATE, "held", None)
            if held is None:
                held = {}
                _THREAD_LOCK_STATE.held = held
            depth = held.get(lock_path, 0)
            if depth > 0:
                held[lock_path] = depth + 1
                try:
                    yield
                finally:
                    held[lock_path] -= 1
                return
            with lock_path.open("a+", encoding="utf-8") as fh:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                held[lock_path] = 1
                try:
                    yield
                finally:
                    held.pop(lock_path, None)
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    @staticmethod
    def _write_record(path: Path, task: TaskRecord) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(task.to_dict(), fh, indent=2, sort_keys=True)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def save(self, task: TaskRecord, *, touch: bool = True) -> None:
        with self._lock():
            now = time.time()
            if task.created_at == 0.0:
                task.created_at = now
            if touch or task.updated_at == 0.0:
                task.updated_at = now
            self._write_record(self._path(task.slug), task)

    def update_if_exists(
        self,
        slug: str,
        mutator: Callable[[TaskRecord], bool],
        *,
        touch: bool = True,
    ) -> TaskRecord | None:
        """Atomically read, mutate, and save an active task only if it still exists."""
        with self._lock():
            current = self.get(slug)
            if current is None:
                return None
            if not mutator(current):
                return current
            self.save(current, touch=touch)
            return current

    def get(self, slug: str) -> TaskRecord | None:
        p = self._path(slug)
        if not p.exists():
            return None
        try:
            return TaskRecord.from_dict(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
            return None

    def delete(self, slug: str) -> bool:
        with self._lock():
            try:
                self._path(slug).unlink()
                return True
            except FileNotFoundError:
                return False

    def archive(self, task: TaskRecord) -> TaskRecord:
        with self._lock():
            now = time.time()
            task.archived_at = now
            task.updated_at = now
            task.status = STATUS_STOPPED
            self._write_record(self._archive_path(task.slug), task)
            self.delete(task.slug)
            return task

    def get_archived(self, slug: str) -> TaskRecord | None:
        p = self._archive_path(slug)
        if not p.exists():
            return None
        try:
            return TaskRecord.from_dict(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
            return None

    def delete_archived(self, slug: str) -> bool:
        try:
            self._archive_path(slug).unlink()
            return True
        except FileNotFoundError:
            return False

    def list_archived(self) -> list[TaskRecord]:
        if not self.archive_dir.exists():
            return []
        tasks: list[TaskRecord] = []
        for p in self.archive_dir.glob("*.json"):
            try:
                tasks.append(TaskRecord.from_dict(json.loads(p.read_text(encoding="utf-8"))))
            except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
                continue
        tasks.sort(key=lambda t: (-t.archived_at, t.slug))
        return tasks

    def restore_from_archive(self, slug: str) -> TaskRecord:
        with self._lock():
            task = self.get_archived(slug)
            if task is None:
                raise KeyError(f"No archived task {slug!r}")
            task.archived_at = 0.0
            task.status = STATUS_RUNNING
            task.message = "Resumed from archive"
            self.save(task)
            self.delete_archived(slug)
            return task

    def list_all(self) -> list[TaskRecord]:
        if not self.dir.exists():
            return []
        tasks: list[TaskRecord] = []
        for p in self.dir.glob("*.json"):
            try:
                tasks.append(TaskRecord.from_dict(json.loads(p.read_text(encoding="utf-8"))))
            except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
                continue
        tasks.sort(key=lambda t: (STATUS_PRIORITY.get(t.status, 99), -t.updated_at, t.slug))
        return tasks

    def update_status(self, slug: str, status: str, message: str = "") -> TaskRecord:
        if status not in VALID_STATUSES:
            raise ValueError(f"Invalid status {status!r}; expected one of {VALID_STATUSES}")
        with self._lock():
            task = self.get(slug)
            if task is None:
                raise KeyError(f"Unknown task {slug!r}")
            task.status = status
            task.message = message
            self.save(task)
            return task
