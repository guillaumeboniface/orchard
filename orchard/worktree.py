"""Fast, lean git worktree creation, WIP archiving, and teardown."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from orchard.config import OrchardConfig
from orchard.hooks import run_hook


class WorktreeError(RuntimeError):
    """Raised when git worktree operations fail."""


@contextmanager
def _git_guard(config: OrchardConfig) -> Iterator[None]:
    guard_path = config.paths.state_dir / "git-worktree.lock"
    guard_path.parent.mkdir(parents=True, exist_ok=True)
    with guard_path.open("a", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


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
        raise WorktreeError(
            f"git {' '.join(args)} failed (exit {proc.returncode}): {proc.stderr.strip()}"
        )
    return proc


def _seen_slots_path(config: OrchardConfig) -> Path:
    return config.paths.state_dir / "seen-slots.json"


def _load_seen_slots(config: OrchardConfig) -> set[str]:
    p = _seen_slots_path(config)
    if not p.exists():
        return set()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return {str(x) for x in data} if isinstance(data, list) else set()
    except (OSError, json.JSONDecodeError):
        return set()


def _mark_slot_seen(config: OrchardConfig, slot_name: str) -> bool:
    seen = _load_seen_slots(config)
    is_new = slot_name not in seen
    if is_new:
        seen.add(slot_name)
        p = _seen_slots_path(config)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(sorted(seen), indent=2), encoding="utf-8")
    return is_new


def _pick_free_slot_dir(worktrees_dir: Path, preferred: Path | None = None) -> Path:
    """Pick preferred path if free, otherwise the lowest unused elastic slot-NN directory."""
    if preferred is not None and preferred.parent == worktrees_dir and not preferred.exists():
        return preferred
    n = 1
    while True:
        candidate = worktrees_dir / f"slot-{n:02d}"
        if not candidate.exists():
            return candidate
        n += 1


def create_ephemeral_worktree(
    config: OrchardConfig,
    slug: str,
    *,
    repo: str | None = None,
    base_ref: str | None = None,
    branch: str | None = None,
    preferred_path: Path | None = None,
    fetch: bool = False,
) -> tuple[Path, str]:
    """Create a lean code-only worktree in an elastic reusable slot-NN directory."""
    repo_cfg = config.repo_config(repo)
    main_repo = repo_cfg.path
    if not main_repo.exists():
        raise WorktreeError(
            f"Repo {repo_cfg.name!r} path does not exist: {main_repo} "
            f"(set [repos.{repo_cfg.name}].path in {config.config_path})"
        )
    branch_name = branch or f"{config.defaults.branch_prefix}/{slug}"
    base = base_ref or repo_cfg.base_ref

    with _git_guard(config):
        config.paths.worktrees_dir.mkdir(parents=True, exist_ok=True)
        _run_git(main_repo, ["worktree", "prune", "--expire", "now"], check=False)
        wt_path = _pick_free_slot_dir(config.paths.worktrees_dir, preferred=preferred_path)

        if fetch:
            _run_git(main_repo, ["fetch", "origin"], check=False)

        exists = _run_git(
            main_repo,
            ["show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"],
            check=False,
        )
        env = {"GIT_LFS_SKIP_SMUDGE": "1"}
        if exists.returncode == 0:
            _run_git(main_repo, ["worktree", "add", str(wt_path), branch_name], env=env)
        else:
            _run_git(
                main_repo,
                ["worktree", "add", "--no-track", "-b", branch_name, str(wt_path), base],
                env=env,
            )

    env_src = repo_cfg.env_local
    if env_src is not None and env_src.exists() and not (wt_path / ".env.local").exists():
        shutil.copy2(env_src, wt_path / ".env.local")

    run_hook(
        config,
        "post_worktree_create",
        slug=slug,
        repo=repo_cfg.name,
        branch=branch_name,
        worktree=wt_path,
    )
    return wt_path, branch_name


def is_first_time_slot(config: OrchardConfig, wt_path: Path) -> bool:
    """Return True (and mark seen) if this worktree slot directory has never been used before."""
    with _git_guard(config):
        return _mark_slot_seen(config, wt_path.name)


def remove_ephemeral_worktree(
    config: OrchardConfig,
    wt_path: Path,
    *,
    repo: str | None = None,
    branch: str | None = None,
    slug: str = "",
    force: bool = False,
) -> None:
    """Cleanly tear down a worktree, running any configured `pre_worktree_remove` hook first."""
    repo_cfg = config.repo_config(repo)
    main_repo = repo_cfg.path

    if wt_path.exists():
        run_hook(
            config,
            "pre_worktree_remove",
            slug=slug,
            repo=repo_cfg.name,
            branch=branch or "",
            worktree=wt_path,
        )

    with _git_guard(config):
        if wt_path.exists():
            args = ["worktree", "remove"]
            if force:
                args.append("--force")
            args.append(str(wt_path))
            _run_git(main_repo, args, check=not force)

        _run_git(main_repo, ["worktree", "prune"], check=False)

        if branch and force:
            _run_git(main_repo, ["branch", "-D", branch], check=False)
        elif branch:
            _run_git(main_repo, ["branch", "-d", branch], check=False)


def snapshot_commit_ref(worktree: Path) -> tuple[str, bool]:
    """Return a commit SHA representing the worktree's current state (including dirty edits)."""
    stash_proc = _run_git(worktree, ["stash", "create"], check=False)
    stash_sha = stash_proc.stdout.strip()
    if stash_proc.returncode == 0 and stash_sha:
        return stash_sha, True
    head_proc = _run_git(worktree, ["rev-parse", "HEAD"])
    return head_proc.stdout.strip(), False


def archive_wip_ref_name(config: OrchardConfig, slug: str) -> str:
    return config.archive_wip_ref(slug)


def save_archive_wip_ref(
    config: OrchardConfig, slug: str, worktree: Path, *, repo: str | None = None
) -> bool:
    """If `worktree` has tracked uncommitted edits, store a stash commit under context WIP ref."""
    if not worktree.exists():
        return False
    stash_proc = _run_git(worktree, ["stash", "create"], check=False)
    stash_sha = stash_proc.stdout.strip()
    if stash_proc.returncode != 0 or not stash_sha:
        return False
    main_repo = config.repo_config(repo).path
    with _git_guard(config):
        _run_git(
            main_repo,
            ["update-ref", archive_wip_ref_name(config, slug), stash_sha],
            check=False,
        )
    return True


def restore_archive_wip_ref(
    config: OrchardConfig, slug: str, worktree: Path, *, repo: str | None = None
) -> bool:
    """Re-apply a previously archived WIP stash commit into `worktree` and delete the ref."""
    ref = archive_wip_ref_name(config, slug)
    main_repo = config.repo_config(repo).path
    show = _run_git(main_repo, ["rev-parse", "--verify", "--quiet", ref], check=False)
    sha = show.stdout.strip()
    if show.returncode != 0 or not sha:
        return False
    applied = _run_git(worktree, ["stash", "apply", sha], check=False)
    if applied.returncode == 0:
        with _git_guard(config):
            _run_git(main_repo, ["update-ref", "-d", ref], check=False)
        return True
    return False


def delete_archive_wip_ref(config: OrchardConfig, slug: str, *, repo: str | None = None) -> None:
    main_repo = config.repo_config(repo).path
    with _git_guard(config):
        _run_git(
            main_repo,
            ["update-ref", "-d", archive_wip_ref_name(config, slug)],
            check=False,
        )


def delete_branch(
    config: OrchardConfig, branch: str, *, repo: str | None = None, force: bool = False
) -> None:
    main_repo = config.repo_config(repo).path
    with _git_guard(config):
        flag = "-D" if force else "-d"
        _run_git(main_repo, ["branch", flag, branch], check=False)
