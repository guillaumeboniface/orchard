"""Pluggable lifecycle hooks and custom task actions."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from orchard.config import ActionConfig, OrchardConfig


@dataclass(frozen=True)
class HookResult:
    hook: str
    command: str
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def build_hook_env(
    config: OrchardConfig,
    *,
    slug: str = "",
    repo: str = "",
    branch: str = "",
    worktree: Path | str | None = None,
    status: str = "",
    message: str = "",
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    env = os.environ.copy()
    env.update(config.merged_env(repo or None))
    env["ORCHARD_CONTEXT"] = config.context
    env["ORCHARD_CONFIG"] = str(config.config_path)
    env["ORCHARD_STATE_DIR"] = str(config.paths.state_dir)
    if slug:
        env["ORCHARD_TASK"] = slug
    if repo:
        env["ORCHARD_REPO"] = repo
    if branch:
        env["ORCHARD_BRANCH"] = branch
    if worktree:
        env["ORCHARD_WORKTREE"] = str(worktree)
    if status:
        env["ORCHARD_STATUS"] = status
    if message:
        env["ORCHARD_MESSAGE"] = message
    if extra:
        env.update(extra)
    return env


def run_hook(
    config: OrchardConfig,
    hook_name: str,
    *,
    slug: str = "",
    repo: str = "",
    branch: str = "",
    worktree: Path | str | None = None,
    status: str = "",
    message: str = "",
    extra_env: dict[str, str] | None = None,
    timeout: float = 120.0,
) -> list[HookResult]:
    """Run global and per-repo shell hooks for *hook_name* (best-effort, non-fatal by default)."""
    commands: list[str] = []
    global_cmd = config.hooks.get(hook_name).strip()
    if global_cmd:
        commands.append(global_cmd)
    if repo and repo in config.repos:
        repo_cmd = config.repos[repo].hooks.get(hook_name).strip()
        if repo_cmd and repo_cmd != global_cmd:
            commands.append(repo_cmd)

    if not commands:
        return []

    cwd: str | None = None
    if worktree and Path(worktree).is_dir():
        cwd = str(worktree)
    elif repo and repo in config.repos and config.repos[repo].path.is_dir():
        cwd = str(config.repos[repo].path)

    env = build_hook_env(
        config,
        slug=slug,
        repo=repo,
        branch=branch,
        worktree=worktree,
        status=status,
        message=message,
        extra=extra_env,
    )

    results: list[HookResult] = []
    for cmd in commands:
        try:
            proc = subprocess.run(
                ["bash", "-lc", cmd],
                cwd=cwd,
                env=env,
                text=True,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
            results.append(
                HookResult(
                    hook=hook_name,
                    command=cmd,
                    returncode=proc.returncode,
                    stdout=proc.stdout,
                    stderr=proc.stderr,
                )
            )
        except subprocess.TimeoutExpired as exc:
            results.append(
                HookResult(
                    hook=hook_name,
                    command=cmd,
                    returncode=124,
                    stdout=exc.stdout.decode("utf-8", errors="replace")
                    if isinstance(exc.stdout, bytes)
                    else (exc.stdout or ""),
                    stderr=f"Hook {hook_name!r} timed out after {timeout:.0f}s",
                )
            )
    return results


def run_action(
    config: OrchardConfig,
    action: ActionConfig,
    *,
    slug: str = "",
    repo: str = "",
    branch: str = "",
    worktree: Path | str | None = None,
) -> int:
    """Execute a configured `[actions.<name>]` command in the task's worktree."""
    cwd: str | None = None
    if worktree and Path(worktree).is_dir():
        cwd = str(worktree)
    elif repo and repo in config.repos and config.repos[repo].path.is_dir():
        cwd = str(config.repos[repo].path)

    env = build_hook_env(
        config,
        slug=slug,
        repo=repo,
        branch=branch,
        worktree=worktree,
    )
    if action.detach:
        subprocess.Popen(
            ["bash", "-lc", action.command],
            cwd=cwd,
            env=env,
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return 0
    proc = subprocess.run(["bash", "-lc", action.command], cwd=cwd, env=env, check=False)
    return proc.returncode
