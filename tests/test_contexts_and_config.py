"""Tests for multi-context isolation, config loading, and namespace separation."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from orchard.agents import tmux_session_name
from orchard.config import add_repo_to_config, load_config
from orchard.contexts import (
    BASE_MOBILE_PORT,
    ContextError,
    create_context,
    get_current_context_name,
    list_contexts,
    remove_context,
    set_current_context_name,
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
    (path / "README.md").write_text("# test\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)
    return path


def test_side_by_side_contexts_are_completely_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ORCHARD_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("ORCHARD_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("ORCHARD_CONTEXT", raising=False)
    monkeypatch.delenv("ORCHARD_CONFIG", raising=False)

    repo_a = _init_git_repo(tmp_path / "repo-work")
    repo_b = _init_git_repo(tmp_path / "repo-personal")

    cfg_work_path = create_context("work", repo_path=repo_a, base_ref="main")
    cfg_pers_path = create_context("personal", repo_path=repo_b, base_ref="main")

    work = load_config(cfg_work_path)
    pers = load_config(cfg_pers_path)

    # Distinct context names, state dirs, worktree dirs
    assert work.context == "work"
    assert pers.context == "personal"
    assert work.paths.state_dir != pers.paths.state_dir
    assert work.paths.worktrees_dir != pers.paths.worktrees_dir

    # Non-overlapping auto-allocated mobile & preview ports
    assert work.mobile.port == BASE_MOBILE_PORT
    assert work.mobile.effective_preview_port == BASE_MOBILE_PORT + 1
    assert pers.mobile.port == BASE_MOBILE_PORT + 2
    assert pers.mobile.effective_preview_port == BASE_MOBILE_PORT + 3

    # Distinct tmux prefixes, systemd units, launchd labels, cookies, git refs
    assert tmux_session_name(work, "fix-bug") == "orchard-work-fix-bug"
    assert tmux_session_name(pers, "fix-bug") == "orchard-personal-fix-bug"
    assert work.monitor_tmux_prefix != pers.monitor_tmux_prefix
    assert work.systemd_unit_prefix != pers.systemd_unit_prefix
    assert work.launchd_label_prefix != pers.launchd_label_prefix
    assert work.mobile_cookie_name != pers.mobile_cookie_name
    assert work.preview_cookie_name != pers.preview_cookie_name
    assert work.archive_wip_ref("fix-bug") != pers.archive_wip_ref("fix-bug")
    assert work.transfer_ref("fix-bug", "t1", "head") != pers.transfer_ref("fix-bug", "t1", "head")

    # Context listing and switching
    assert get_current_context_name() == "work"
    set_current_context_name("personal")
    assert get_current_context_name() == "personal"
    assert len(list_contexts()) == 2

    # Env var override works cleanly
    monkeypatch.setenv("ORCHARD_CONTEXT", "work")
    assert load_config().context == "work"


def test_local_config_deep_merge_and_repo_add(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ORCHARD_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("ORCHARD_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("ORCHARD_CONTEXT", raising=False)
    monkeypatch.delenv("ORCHARD_CONFIG", raising=False)

    repo_a = _init_git_repo(tmp_path / "alpha")
    repo_b = _init_git_repo(tmp_path / "beta")
    cfg_path = create_context("dev", repo_path=repo_a, base_ref="main")

    # Add sibling config.local.toml
    local_cfg = cfg_path.with_suffix(".local.toml")
    local_cfg.write_text('[mobile]\nport = 9100\n[defaults]\nagent = "codex"\n', encoding="utf-8")

    cfg = load_config(cfg_path)
    assert cfg.mobile.port == 9100
    assert cfg.defaults.agent == "codex"
    assert cfg.local_config_path == local_cfg

    added = add_repo_to_config(cfg, "beta", repo_b, base_ref="main")
    assert added.name == "beta"
    assert added.path == repo_b.resolve()

    assert remove_context("dev") is True
    with pytest.raises(ContextError):
        set_current_context_name("dev")
