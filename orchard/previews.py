"""Static HTML/image preview registry and safe file resolution for `orchard preview`."""

from __future__ import annotations

import fcntl
import html
import json
import mimetypes
import os
import shutil
import socket
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

from orchard.config import OrchardConfig
from orchard.tasks import sanitize_slug

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[Path, threading.RLock] = {}
_THREAD_LOCK_STATE = threading.local()

_EXTRA_MIME_TYPES: dict[str, str] = {
    ".avif": "image/avif",
    ".css": "text/css; charset=utf-8",
    ".gif": "image/gif",
    ".htm": "text/html; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".ico": "image/x-icon",
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".log": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".mov": "video/quicktime",
    ".mp4": "video/mp4",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".txt": "text/plain; charset=utf-8",
    ".wasm": "application/wasm",
    ".webm": "video/webm",
    ".webp": "image/webp",
}

_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".avif"})


class PreviewError(RuntimeError):
    """Raised when a preview cannot be registered or resolved."""


@dataclass
class PreviewRecord:
    name: str
    root_dir: str
    entry_file: str = ""
    task: str = ""
    title: str = ""
    copied: bool = False
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PreviewRecord:
        return cls(
            name=str(data["name"]),
            root_dir=str(data["root_dir"]),
            entry_file=str(data.get("entry_file", "")),
            task=str(data.get("task", "")),
            title=str(data.get("title", "")),
            copied=bool(data.get("copied", False)),
            created_at=float(data.get("created_at", 0.0)),
            updated_at=float(data.get("updated_at", 0.0)),
        )

    @property
    def url_path(self) -> str:
        return f"/preview/{quote(self.name, safe='')}/"

    def root_exists(self) -> bool:
        root = Path(self.root_dir)
        if not root.is_dir():
            return False
        if self.entry_file:
            return (root / self.entry_file).is_file()
        return True


def _get_thread_lock(path: Path) -> threading.RLock:
    resolved = path.resolve()
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(resolved)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[resolved] = lock
        return lock


class PreviewStore:
    """File-locked JSON store of static previews under `<state_dir>/previews.json`."""

    def __init__(self, config: OrchardConfig) -> None:
        self.config = config
        self.state_dir = config.paths.state_dir
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.state_dir / "previews.json"
        self.lock_path = self.state_dir / "previews.lock"
        self.snapshots_dir = self.state_dir / "previews"

    @contextmanager
    def _locked(self) -> Iterator[None]:
        tlock = _get_thread_lock(self.lock_path)
        depths: dict[Path, int] | None = getattr(_THREAD_LOCK_STATE, "depths", None)
        if depths is None:
            depths = {}
            _THREAD_LOCK_STATE.depths = depths
        key = self.lock_path.resolve()
        with tlock:
            depth = depths.get(key, 0)
            depths[key] = depth + 1
            fh = None
            try:
                if depth == 0:
                    fh = open(self.lock_path, "a+")
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                yield
            finally:
                depths[key] = depth
                if depth == 0:
                    depths.pop(key, None)
                if fh is not None:
                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    finally:
                        fh.close()

    def _read_raw(self) -> dict[str, dict[str, Any]]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, dict)}

    def _write_raw(self, data: dict[str, dict[str, Any]]) -> None:
        fd, tmp = tempfile.mkstemp(dir=self.state_dir, prefix=".previews.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2, sort_keys=True)
            os.replace(tmp, self.path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _cleanup_snapshot(self, name: str) -> None:
        snap = (self.snapshots_dir / name).resolve()
        base = self.snapshots_dir.resolve()
        if snap.is_relative_to(base) and snap != base and snap.exists():
            shutil.rmtree(snap, ignore_errors=True)

    @staticmethod
    def _rewrite_internal_symlinks(src_root: Path, staged_root: Path) -> None:
        src_resolved = src_root.resolve()
        for dirpath, dirnames, filenames in os.walk(staged_root, followlinks=False):
            cur = Path(dirpath)
            rel_dir = cur.relative_to(staged_root)
            for entry_name in (*dirnames, *filenames):
                staged_entry = cur / entry_name
                if not staged_entry.is_symlink():
                    continue
                orig_entry = src_resolved / rel_dir / entry_name
                try:
                    orig_target = orig_entry.resolve(strict=True)
                except (OSError, RuntimeError):
                    continue
                if not orig_target.is_relative_to(src_resolved):
                    continue
                rel_target = orig_target.relative_to(src_resolved)
                new_target = staged_root / rel_target
                rel_link = os.path.relpath(new_target, staged_entry.parent)
                staged_entry.unlink()
                staged_entry.symlink_to(rel_link)

    def register(
        self,
        target: str | Path,
        *,
        name: str | None = None,
        task: str = "",
        title: str = "",
        copy: bool = False,
    ) -> PreviewRecord:
        src = Path(target).expanduser().resolve()
        if not src.exists():
            raise PreviewError(f"Preview target does not exist: {src}")

        is_file = src.is_file()
        if not is_file and not src.is_dir():
            raise PreviewError(f"Preview target must be a file or directory: {src}")

        raw_name = (name or "").strip()
        if not raw_name:
            raw_name = task.strip() or (src.stem if is_file else src.name)
        slug = sanitize_slug(raw_name)

        now = time.time()
        with self._locked():
            data = self._read_raw()
            prev_raw = data.get(slug)
            created_at = float(prev_raw.get("created_at", now)) if prev_raw else now

            if copy:
                if is_file:
                    raise PreviewError(
                        "Cannot use --copy with a single file because sibling assets would not "
                        f"be included. Publish the containing directory instead "
                        f"(e.g. `orchard preview {src.parent} --copy`), or omit --copy."
                    )
                self.snapshots_dir.mkdir(parents=True, exist_ok=True)
                snap_dir = self.snapshots_dir / slug
                staging_parent = Path(
                    tempfile.mkdtemp(dir=self.snapshots_dir, prefix=f".{slug}.staging.")
                )
                staged = staging_parent / "content"
                backup_dir: Path | None = None
                try:
                    shutil.copytree(src, staged, symlinks=True)
                    self._rewrite_internal_symlinks(src, staged)
                    if snap_dir.exists():
                        backup_dir = Path(
                            tempfile.mkdtemp(dir=self.snapshots_dir, prefix=f".{slug}.backup.")
                        )
                        shutil.rmtree(backup_dir)
                        os.rename(snap_dir, backup_dir)
                    os.rename(staged, snap_dir)
                except Exception:
                    if backup_dir is not None and backup_dir.exists() and not snap_dir.exists():
                        try:
                            os.rename(backup_dir, snap_dir)
                        except OSError:
                            pass
                    raise
                finally:
                    shutil.rmtree(staging_parent, ignore_errors=True)
                if backup_dir is not None:
                    shutil.rmtree(backup_dir, ignore_errors=True)
                root_dir = snap_dir.resolve()
                entry_file = ""
            else:
                if prev_raw and prev_raw.get("copied"):
                    self._cleanup_snapshot(slug)
                if is_file:
                    root_dir = src.parent.resolve()
                    entry_file = src.name
                else:
                    root_dir = src.resolve()
                    entry_file = ""

            rec = PreviewRecord(
                name=slug,
                root_dir=str(root_dir),
                entry_file=entry_file,
                task=task.strip(),
                title=title.strip(),
                copied=copy,
                created_at=created_at,
                updated_at=now,
            )
            data[slug] = rec.to_dict()
            self._write_raw(data)
            return rec

    def get(self, name: str) -> PreviewRecord | None:
        with self._locked():
            raw = self._read_raw().get(name)
            return PreviewRecord.from_dict(raw) if raw else None

    def list(self) -> list[PreviewRecord]:
        with self._locked():
            records = [PreviewRecord.from_dict(v) for v in self._read_raw().values()]
        records.sort(key=lambda r: (-r.updated_at, r.name))
        return records

    def remove(self, name: str) -> bool:
        with self._locked():
            data = self._read_raw()
            raw = data.pop(name, None)
            if raw is None:
                return False
            self._write_raw(data)
            if raw.get("copied"):
                self._cleanup_snapshot(name)
            return True

    def remove_for_task(self, task_slug: str, *, include_copied: bool = False) -> list[str]:
        if not task_slug:
            return []
        removed: list[str] = []
        with self._locked():
            data = self._read_raw()
            for slug, raw in list(data.items()):
                if str(raw.get("task", "")) != task_slug:
                    continue
                is_copied = bool(raw.get("copied", False))
                if is_copied and not include_copied:
                    continue
                data.pop(slug, None)
                removed.append(slug)
                if is_copied:
                    self._cleanup_snapshot(slug)
            if removed:
                self._write_raw(data)
        return removed


def guess_content_type(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in _EXTRA_MIME_TYPES:
        return _EXTRA_MIME_TYPES[ext]
    guessed, _ = mimetypes.guess_type(str(path))
    if guessed:
        if guessed.startswith("text/"):
            return f"{guessed}; charset=utf-8"
        return guessed
    return "application/octet-stream"


def resolve_preview_target(record: PreviewRecord, rel_path: str) -> tuple[Path, bool]:
    root = Path(record.root_dir).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Preview root directory no longer exists: {root}")

    decoded = unquote(rel_path)
    if "\x00" in decoded:
        raise PermissionError("Invalid null byte in preview path.")

    clean_rel = decoded.lstrip("/")
    if not clean_rel:
        if record.entry_file:
            candidate = (root / record.entry_file).resolve()
            if not candidate.is_relative_to(root):
                raise PermissionError("Preview entry file escapes preview root.")
            if not candidate.is_file():
                raise FileNotFoundError(f"Preview entry file not found: {record.entry_file}")
            return candidate, False
        index_html = (root / "index.html").resolve()
        if index_html.is_relative_to(root) and index_html.is_file():
            return index_html, False
        return root, True

    parts = [p for p in clean_rel.split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise PermissionError("Path traversal is not allowed.")

    candidate = (root / Path(*parts)).resolve()
    if not candidate.is_relative_to(root):
        raise PermissionError("Requested path escapes preview root.")
    if not candidate.exists():
        raise FileNotFoundError(f"Not found: {clean_rel}")

    if candidate.is_dir():
        if not rel_path.endswith("/"):
            return candidate, True
        index_html = (candidate / "index.html").resolve()
        if index_html.is_relative_to(root) and index_html.is_file():
            return index_html, False
        return candidate, True

    return candidate, False


def is_server_listening(host: str, port: int, timeout: float = 0.5) -> bool:
    probe_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
    try:
        with socket.create_connection((probe_host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _format_age(ts: float) -> str:
    if ts <= 0:
        return ""
    delta = max(0, int(time.time() - ts))
    if delta < 60:
        return f"{delta}s ago"
    if delta < 3600:
        return f"{delta // 60}m ago"
    if delta < 86400:
        return f"{delta // 3600}h ago"
    return f"{delta // 86400}d ago"


def _format_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KiB"
    return f"{size / (1024 * 1024):.1f} MiB"


_BASE_PREVIEW_CSS = """
:root { color-scheme: dark; }
body {
  margin: 0; padding: 24px;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  background: #0f1117; color: #e6edf3; line-height: 1.5;
}
a { color: #58a6ff; text-decoration: none; }
a:hover { text-decoration: underline; }
.wrap { max-width: 1100px; margin: 0 auto; }
header { display: flex; align-items: baseline; justify-content: space-between; gap: 12px;
  border-bottom: 1px solid #262c36; padding-bottom: 12px; margin-bottom: 20px; flex-wrap: wrap; }
h1 { margin: 0; font-size: 1.35rem; }
.muted { color: #8b949e; font-size: 0.9rem; }
.badge { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 0.78rem;
  background: #1f2937; color: #93c5fd; margin-left: 6px; }
.badge.warn { background: #3b1d1d; color: #fca5a5; }
.list { display: grid; gap: 12px; }
.card { background: #161b22; border: 1px solid #262c36; border-radius: 10px; padding: 14px 16px; }
.card-title { font-weight: 600; font-size: 1.05rem; }
.gallery { display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
  gap: 14px; margin-top: 16px; }
.thumb { background: #161b22; border: 1px solid #262c36; border-radius: 10px; overflow: hidden;
  display: flex; flex-direction: column; }
.thumb img { width: 100%; height: 180px; object-fit: contain; background: #090b10; display: block; }
.thumb .cap { padding: 8px 10px; font-size: 0.85rem; word-break: break-all; }
table { width: 100%; border-collapse: collapse; margin-top: 12px; }
th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid #21262d; }
th { color: #8b949e; font-weight: 500; font-size: 0.85rem; }
"""


def render_preview_index_html(
    records: list[PreviewRecord], *, mobile_url: str = "", context: str = ""
) -> str:
    items: list[str] = []
    for rec in records:
        exists = rec.root_exists()
        name_esc = html.escape(rec.name)
        title_html = f'<div class="muted">{html.escape(rec.title)}</div>' if rec.title else ""
        task_badge = f'<span class="badge">{html.escape(rec.task)}</span>' if rec.task else ""
        snap_badge = '<span class="badge">snapshot</span>' if rec.copied else ""
        missing_badge = "" if exists else '<span class="badge warn">missing on disk</span>'
        age = html.escape(_format_age(rec.updated_at))
        entry_note = f" ({html.escape(rec.entry_file)})" if rec.entry_file else ""
        items.append(
            f'<div class="card">'
            f'<div class="card-title"><a href="{html.escape(rec.url_path)}">{name_esc}</a>'
            f"{task_badge}{snap_badge}{missing_badge}</div>"
            f"{title_html}"
            f'<div class="muted">{html.escape(rec.root_dir)}{entry_note}'
            f"{' · ' + age if age else ''}</div>"
            f"</div>"
        )
    body = (
        '<div class="list">' + "".join(items) + "</div>"
        if items
        else (
            '<p class="muted">No previews registered yet. '
            "Run <code>orchard preview &lt;path&gt;</code> on the host.</p>"
        )
    )
    label = f"orchard ({context})" if context else "orchard"
    back_link = (
        f'<a href="{html.escape(mobile_url)}">← {html.escape(label)} mobile</a>'
        if mobile_url
        else ""
    )
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{html.escape(label)} previews</title><style>{_BASE_PREVIEW_CSS}</style></head>"
        "<body><div class='wrap'>"
        f"<header><h1>{html.escape(label)} previews</h1>{back_link}</header>"
        f"{body}</div></body></html>"
    )


def render_directory_listing_html(
    record: PreviewRecord,
    dir_path: Path,
    rel_dir: str,
) -> str:
    root = Path(record.root_dir).resolve()
    entries: list[Path] = []
    try:
        for child in sorted(dir_path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            if child.name.startswith("."):
                continue
            try:
                if not child.resolve().is_relative_to(root):
                    continue
            except OSError:
                continue
            entries.append(child)
    except OSError:
        entries = []

    images: list[tuple[str, str]] = []
    rows: list[str] = []

    clean_rel = rel_dir.strip("/")
    if clean_rel:
        rows.append('<tr><td><a href="../">../</a></td><td class="muted">dir</td></tr>')

    for child in entries:
        is_dir = child.is_dir()
        href = quote(child.name, safe="") + ("/" if is_dir else "")
        label = html.escape(child.name + ("/" if is_dir else ""))
        size_str = "dir"
        if not is_dir:
            try:
                size_str = _format_size(child.stat().st_size)
            except OSError:
                size_str = ""
            if child.suffix.lower() in _IMAGE_EXTS:
                images.append((href, child.name))
        rows.append(
            f'<tr><td><a href="{href}">{label}</a></td><td class="muted">{size_str}</td></tr>'
        )

    gallery_html = ""
    if images:
        cards = [
            f'<a class="thumb" href="{href}" target="_blank" rel="noopener">'
            f'<img src="{href}" alt="{html.escape(name)}" loading="lazy">'
            f'<div class="cap">{html.escape(name)}</div></a>'
            for href, name in images
        ]
        gallery_html = f'<div class="gallery">{"".join(cards)}</div>'

    heading = html.escape(f"{record.name}/{clean_rel}" if clean_rel else record.name)
    subtitle = f'<div class="muted">{html.escape(record.title)}</div>' if record.title else ""
    table_html = (
        f"<table><thead><tr><th>Name</th><th>Size</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
        if rows
        else '<p class="muted">Empty directory.</p>'
    )
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{heading} — orchard preview</title><style>{_BASE_PREVIEW_CSS}</style></head>"
        "<body><div class='wrap'>"
        f"<header><div><h1>{heading}</h1>{subtitle}</div>"
        "<a href='/preview/'>All previews</a></header>"
        f"{gallery_html}{table_html}</div></body></html>"
    )
