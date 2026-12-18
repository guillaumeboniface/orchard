"""Tests for CLI commands and transfer bundle export/import roundtrip."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from orchard.cli import main
from orchard.config import load_config
from orchard.contexts import create_context
from orchard.tasks import STATUS_RUNNING, TaskRecord, TaskStore
from orchard.transfer import (
    export_task_bundle,
    inspect_task_for_export,
    list_tasks_for_transfer,
    preflight_target,
)
from orchard.worktree import create_ephemeral_worktree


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
    (path / "app.py").write_text("print('hello')\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)
    return path


def test_cli_init_context_repo_and_notify(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORCHARD_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("ORCHARD_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("ORCHARD_CONTEXT", raising=False)
    monkeypatch.delenv("ORCHARD_CONFIG", raising=False)

    repo = _init_git_repo(tmp_path / "demo-repo")
    assert main(["init", "personal", "--repo", str(repo), "--base-ref", "main"]) == 0
    assert main(["context", "list"]) == 0
    assert main(["context", "show"]) == 0
    assert main(["-c", "personal", "repo", "list"]) == 0
    assert main(["-c", "personal", "inbox"]) == 0
    assert main(["-c", "personal", "archive"]) == 0
    assert main(["-c", "personal", "stats", "--no-remote"]) == 0
    assert main(["-c", "personal", "monitors", "list"]) == 0
    assert main(["-c", "personal", "lease", "status"]) == 0
    assert main(["-c", "personal", "reap"]) == 0

    called: dict[str, object] = {}

    def _fake_run_tui(
        config: object,
        *,
        refresh_seconds: float = 2.0,
        include_remote: bool = True,
        mobile: bool | None = None,
        mobile_host: str | None = None,
        mobile_port: int | None = None,
    ) -> None:
        called.update(
            {
                "refresh_seconds": refresh_seconds,
                "include_remote": include_remote,
                "mobile": mobile,
                "mobile_host": mobile_host,
                "mobile_port": mobile_port,
            }
        )

    monkeypatch.setattr("orchard.notify.run_tui", _fake_run_tui)
    assert main(["-c", "personal", "tui", "--mobile", "--no-remote"]) == 0
    assert called["mobile"] is True
    assert called["include_remote"] is False

    # `orchard repo new` creates, initializes, commits, and registers a brand-new repo
    new_repo_dir = tmp_path / "brand-new"
    assert main(["-c", "personal", "repo", "new", "brand-new", str(new_repo_dir)]) == 0
    assert (new_repo_dir / ".git").is_dir()
    assert (new_repo_dir / "README.md").is_file()
    reloaded = load_config(context="personal")
    assert "brand-new" in reloaded.repos
    assert reloaded.repos["brand-new"].base_ref == "main"
    wt, branch = create_ephemeral_worktree(reloaded, "first-task", repo="brand-new")
    assert wt.is_dir() and branch == "orchard/first-task"


def test_transfer_inspect_preflight_and_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ORCHARD_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("ORCHARD_DATA_HOME", str(tmp_path / "data"))
    repo = _init_git_repo(tmp_path / "tr-repo")
    cfg_path = create_context("trctx", repo_path=repo, base_ref="main")
    cfg = load_config(cfg_path)

    wt, branch = create_ephemeral_worktree(cfg, "move-me")
    (wt / "notes.txt").write_text("untracked note\n", encoding="utf-8")
    store = TaskStore(cfg)
    store.save(
        TaskRecord(
            slug="move-me",
            agent="claude",
            branch=branch,
            worktree=str(wt),
            tmux_session="orchard-trctx-move-me",
            prompt="Refactor parser",
            repo="tr-repo",
            status=STATUS_RUNNING,
        )
    )

    listed = list_tasks_for_transfer(cfg)
    assert any(item["slug"] == "move-me" for item in listed["active"])

    inspected = inspect_task_for_export(cfg, "move-me")
    assert inspected["slug"] == "move-me"
    assert inspected["branch"] == "orchard/move-me"

    pre = preflight_target(
        cfg,
        slug="move-me-2",
        repo="tr-repo",
        branch="orchard/move-me-2",
        agent="claude",
    )
    assert pre["context"] == "trctx"

    bundle_bytes, manifest = export_task_bundle(
        cfg,
        "move-me",
        transfer_id="abc12345",
        stage_export_refs=True,
        force=True,
        handoff=True,
    )
    assert len(bundle_bytes) > 0
    assert manifest["task"]["slug"] == "move-me"
    assert manifest["head_ref"].startswith("refs/orchard/trctx/transfer-export/")
