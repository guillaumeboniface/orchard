"""Tests for resource pool broker, lifecycle hooks, worktrees, tasks, and previews."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from orchard.broker import STANDARD, URGENT, BrokerError, PoolBroker
from orchard.config import load_config
from orchard.contexts import create_context
from orchard.hooks import run_hook
from orchard.previews import PreviewStore, resolve_preview_target
from orchard.tasks import STATUS_NEEDS_INPUT, STATUS_RUNNING, TaskRecord, TaskStore, filter_tasks
from orchard.worktree import (
    create_ephemeral_worktree,
    remove_ephemeral_worktree,
    restore_archive_wip_ref,
    save_archive_wip_ref,
)


def _init_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"], cwd=path, check=True, capture_output=True
    )
    (path / "hello.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)
    return path


def test_worktree_wip_roundtrip_and_hooks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORCHARD_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("ORCHARD_DATA_HOME", str(tmp_path / "data"))
    repo = _init_git_repo(tmp_path / "myrepo")
    cfg_path = create_context("pers", repo_path=repo, base_ref="main")

    hook_log = tmp_path / "hooks.log"
    cfg_text = cfg_path.read_text(encoding="utf-8")
    cfg_text = cfg_text.replace(
        '# post_worktree_create = ""',
        f'post_worktree_create = "echo create:$ORCHARD_CONTEXT:$ORCHARD_TASK >> {hook_log}"',
    ).replace(
        '# pre_worktree_remove = ""',
        f'pre_worktree_remove = "echo remove:$ORCHARD_CONTEXT:$ORCHARD_TASK >> {hook_log}"',
    )
    cfg_path.write_text(cfg_text, encoding="utf-8")
    cfg = load_config(cfg_path)

    wt, branch = create_ephemeral_worktree(cfg, "feat-1")
    assert branch == "orchard/feat-1"
    assert wt.is_dir()

    # Dirty tracked file, save WIP under context-namespaced ref, remove worktree
    (wt / "hello.txt").write_text("v2-wip\n", encoding="utf-8")
    assert save_archive_wip_ref(cfg, "feat-1", wt) is True
    remove_ephemeral_worktree(cfg, wt, slug="feat-1", force=True)
    assert not wt.exists()

    # Recreate worktree on same branch & restore WIP
    wt2, branch2 = create_ephemeral_worktree(cfg, "feat-1", branch=branch)
    assert branch2 == branch
    assert restore_archive_wip_ref(cfg, "feat-1", wt2) is True
    assert (wt2 / "hello.txt").read_text(encoding="utf-8") == "v2-wip\n"

    logged = hook_log.read_text(encoding="utf-8").splitlines()
    assert "create:pers:feat-1" in logged
    assert "remove:pers:feat-1" in logged


def test_pool_broker_shared_slot_mutual_exclusion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ORCHARD_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("ORCHARD_DATA_HOME", str(tmp_path / "data"))
    cfg_path = create_context("pooltest")
    with cfg_path.open("a", encoding="utf-8") as fh:
        fh.write(
            '\n[pools.gpu]\nslots = ["shared-1"]\n'
            '[pools.build]\nslots = ["shared-1", "build-2"]\n'
            "[slots.shared-1]\n[slots.build-2]\n"
        )
    cfg = load_config(cfg_path)
    broker = PoolBroker(cfg)

    lease1 = broker.acquire("gpu", "task-a", priority=URGENT, track_pid=False)
    assert lease1.slot == "shared-1"

    # gpu has no free slots now
    with pytest.raises(BrokerError):
        broker.acquire("gpu", "task-b", wait=False, track_pid=False)

    # build automatically gets build-2 because shared-1 is leased by gpu
    lease2 = broker.acquire("build", "task-b", priority=STANDARD, track_pid=False)
    assert lease2.slot == "build-2"

    assert broker.release("shared-1", "task-a") is True
    assert broker.release_holder("task-b") == ["build-2"]


def test_task_store_previews_and_on_notify_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ORCHARD_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("ORCHARD_DATA_HOME", str(tmp_path / "data"))
    cfg_path = create_context("tstore")
    cfg = load_config(cfg_path)

    store = TaskStore(cfg)
    t1 = TaskRecord(
        slug="alpha",
        agent="claude",
        branch="orchard/alpha",
        worktree=str(tmp_path / "wt1"),
        tmux_session="orchard-tstore-alpha",
        prompt="Fix login",
        repo="web",
        status=STATUS_RUNNING,
    )
    t2 = TaskRecord(
        slug="beta",
        agent="agy",
        branch="orchard/beta",
        worktree=str(tmp_path / "wt2"),
        tmux_session="orchard-tstore-beta",
        prompt="Add search",
        repo="api",
        status=STATUS_NEEDS_INPUT,
    )
    store.save(t1)
    store.save(t2)

    listed = store.list_all()
    assert [t.slug for t in listed] == ["beta", "alpha"]
    assert [t.slug for t in filter_tasks(listed, "login")] == ["alpha"]

    # Preview registration & traversal protection
    demo_dir = tmp_path / "demo"
    demo_dir.mkdir()
    (demo_dir / "index.html").write_text("<h1>Hi</h1>", encoding="utf-8")
    pstore = PreviewStore(cfg)
    rec = pstore.register(demo_dir, task="alpha", copy=True)
    target, is_dir = resolve_preview_target(rec, "")
    assert not is_dir and target.name == "index.html"
    with pytest.raises(PermissionError):
        resolve_preview_target(rec, "../etc/passwd")

    # Non-configured hook returns empty list cleanly
    assert run_hook(cfg, "on_notify", slug="alpha") == []
