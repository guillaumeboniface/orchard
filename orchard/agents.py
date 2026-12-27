"""Pluggable agent CLI adapters (claude, codex, agy, plus custom [agents.*]) in tmux + cgroups."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from orchard.config import OrchardConfig

BUILTIN_AGENTS = ("claude", "codex", "agy")


class AgentError(RuntimeError):
    """Raised when launching or managing an agent session fails."""


def supported_agents(config: OrchardConfig | None = None) -> tuple[str, ...]:
    if config is None or not config.agents:
        return BUILTIN_AGENTS
    extra = tuple(name for name in config.agents if name not in BUILTIN_AGENTS)
    return BUILTIN_AGENTS + extra


def tmux_session_name(config: OrchardConfig, slug: str) -> str:
    safe = slug.replace(".", "-").replace(":", "-")
    return f"{config.tmux_prefix}{safe}"


def tmux_session_exists(session: str) -> bool:
    if not shutil.which("tmux"):
        return False
    proc = subprocess.run(
        ["tmux", "has-session", "-t", session],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return proc.returncode == 0


def kill_tmux_session(session: str) -> bool:
    if not tmux_session_exists(session):
        return False
    proc = subprocess.run(
        ["tmux", "kill-session", "-t", session],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return proc.returncode == 0


def render_protocol(
    config: OrchardConfig, slug: str, branch: str, *, repo: str | None = None
) -> str:
    repo_cfg = config.repo_config(repo)
    proto_path = repo_cfg.protocol_prompt
    if proto_path is None or not proto_path.exists():
        return ""
    raw = proto_path.read_text(encoding="utf-8")
    return (
        raw.replace("$ORCHARD_TASK", slug)
        .replace("$ORCHARD_BRANCH", branch)
        .replace("$ORCHARD_REPO", repo_cfg.name)
        .replace("$ORCHARD_CONTEXT", config.context)
    )


def orchard_cli_command(config: OrchardConfig) -> str:
    found = shutil.which("orchard")
    if found:
        return shlex.quote(found)
    return f"{shlex.quote(sys.executable)} -m orchard.cli"


def _write_claude_hooks_settings(config: OrchardConfig, slug: str) -> Path:
    """Create a per-task Claude Code settings file that pings `orchard notify`."""
    hooks_dir = config.paths.state_dir / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    settings_path = hooks_dir / f"{slug}-claude.json"
    cli = f"{orchard_cli_command(config)} --config {shlex.quote(str(config.config_path))}"
    notify_stop = (
        f'{cli} notify needs_input "Claude finished turn and is waiting for input" '
        f"--task {shlex.quote(slug)} --if-running || true"
    )
    notify_attn = (
        f'{cli} notify needs_input "Claude needs your attention" '
        f"--task {shlex.quote(slug)} --if-running || true"
    )
    payload = {
        "hooks": {
            "Stop": [{"hooks": [{"type": "command", "command": notify_stop}]}],
            "Notification": [{"hooks": [{"type": "command", "command": notify_attn}]}],
        }
    }
    settings_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return settings_path


def lookup_agy_conversation_id(worktree: Path) -> str:
    """Read-only lookup of agy's last conversation ID for this worktree path."""
    data_dir = Path(
        os.environ.get("ANTIGRAVITY_DATA_DIR", str(Path.home() / ".gemini" / "antigravity-cli"))
    ).expanduser()
    cache_path = data_dir / "cache" / "last_conversations.json"
    if not cache_path.exists():
        return ""
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    if not isinstance(data, dict):
        return ""
    resolved = str(worktree.resolve())
    for key in (str(worktree), resolved):
        val = data.get(key)
        if isinstance(val, str) and val:
            return val
    return ""


def _ensure_agent_binary(binary: str, agent_name: str) -> None:
    if not shutil.which(binary):
        raise AgentError(f"Agent binary {binary!r} (for agent {agent_name!r}) not found on PATH")


def build_resume_command(
    config: OrchardConfig,
    agent: str,
    *,
    slug: str,
    branch: str,
    repo: str | None = None,
    conversation_id: str = "",
) -> list[str]:
    if agent in config.agents:
        custom = config.agents[agent]
        base_cmd = list(custom.resume_command or custom.command)
        _ensure_agent_binary(base_cmd[0], agent)
        return [
            part.replace("{conversation_id}", conversation_id).replace("{slug}", slug)
            for part in base_cmd
        ]

    if agent not in BUILTIN_AGENTS:
        known = ", ".join(supported_agents(config))
        raise AgentError(f"Unsupported agent {agent!r}; choose from {known}")
    _ensure_agent_binary(agent, agent)

    if agent == "claude":
        settings_path = _write_claude_hooks_settings(config, slug)
        protocol = render_protocol(config, slug, branch, repo=repo).strip()
        cmd = ["claude", "--settings", str(settings_path)]
        if conversation_id:
            cmd.extend(["--resume", conversation_id])
        else:
            cmd.append("--continue")
        if protocol:
            cmd.extend(["--append-system-prompt", protocol])
        return cmd

    if agent == "codex":
        if conversation_id:
            return ["codex", "resume", conversation_id]
        return ["codex", "resume", "--last"]

    if conversation_id:
        return ["agy", "-r", conversation_id]
    return ["agy", "-c"]


def build_agent_command(
    config: OrchardConfig,
    agent: str,
    prompt: str,
    *,
    slug: str,
    branch: str,
    repo: str | None = None,
) -> list[str]:
    protocol = render_protocol(config, slug, branch, repo=repo).strip()
    if protocol and prompt.lstrip().startswith("/"):
        combined_prompt = f"{prompt.lstrip()}\n\n---\n\n{protocol}"
    elif protocol:
        combined_prompt = f"{protocol}\n\n---\n\n## Task\n{prompt}"
    else:
        combined_prompt = prompt

    if agent in config.agents:
        custom = config.agents[agent]
        cmd = list(custom.command)
        _ensure_agent_binary(cmd[0], agent)
        if combined_prompt:
            if custom.prompt_mode == "flag" and custom.prompt_flag:
                cmd.extend([custom.prompt_flag, combined_prompt])
            else:
                cmd.append(combined_prompt)
        return cmd

    if agent not in BUILTIN_AGENTS:
        known = ", ".join(supported_agents(config))
        raise AgentError(f"Unsupported agent {agent!r}; choose from {known}")
    _ensure_agent_binary(agent, agent)

    if agent == "claude":
        settings_path = _write_claude_hooks_settings(config, slug)
        cmd = ["claude", "--settings", str(settings_path)]
        if protocol:
            cmd.extend(["--append-system-prompt", protocol])
        if prompt:
            cmd.append(prompt)
        return cmd

    if agent == "codex":
        return ["codex", combined_prompt] if combined_prompt else ["codex"]

    return ["agy", "-i", combined_prompt] if combined_prompt else ["agy"]


def _wrap_with_cgroup(config: OrchardConfig, slug: str, cmd: list[str]) -> list[str]:
    if not config.cgroups.enabled or not shutil.which("systemd-run"):
        return cmd
    unit = f"{config.systemd_unit_prefix}-agent-{slug}-{os.getpid()}"
    return [
        "systemd-run",
        "--user",
        "--scope",
        "--quiet",
        f"--unit={unit}",
        "-p",
        f"MemoryHigh={config.cgroups.agent_memory_high}",
        "-p",
        f"MemoryMax={config.cgroups.agent_memory_max}",
        "--",
        *cmd,
    ]


def spawn_agent_tmux(
    config: OrchardConfig,
    *,
    slug: str,
    agent: str,
    branch: str,
    worktree: Path,
    repo: str | None = None,
    prompt: str = "",
    resume: bool = False,
    conversation_id: str = "",
) -> str:
    """Launch (or resume) an agent inside a detached context-namespaced tmux session."""
    if not shutil.which("tmux"):
        raise AgentError("tmux is required to spawn managed agent sessions")

    session = tmux_session_name(config, slug)
    if tmux_session_exists(session):
        raise AgentError(f"tmux session {session!r} already exists")

    repo_name = config.repo_config(repo).name
    if resume:
        agent_cmd = build_resume_command(
            config, agent, slug=slug, branch=branch, repo=repo_name, conversation_id=conversation_id
        )
    else:
        agent_cmd = build_agent_command(
            config, agent, prompt, slug=slug, branch=branch, repo=repo_name
        )
    wrapped_cmd = _wrap_with_cgroup(config, slug, agent_cmd)

    launch_dir = config.paths.state_dir / "launchers"
    launch_dir.mkdir(parents=True, exist_ok=True)
    launcher = launch_dir / f"{slug}.sh"

    cli = f"{orchard_cli_command(config)} --config {shlex.quote(str(config.config_path))}"
    quoted_cmd = " ".join(shlex.quote(part) for part in wrapped_cmd)

    extra_exports = "".join(
        f"export {k}={shlex.quote(v)}\n"
        for k, v in config.merged_env(repo_name).items()
        if k.isidentifier()
    )

    script = (
        "#!/usr/bin/env bash\n"
        "set -u\n"
        f"export ORCHARD_CONTEXT={shlex.quote(config.context)}\n"
        f"export ORCHARD_CONFIG={shlex.quote(str(config.config_path))}\n"
        f"export ORCHARD_TASK={shlex.quote(slug)}\n"
        f"export ORCHARD_REPO={shlex.quote(repo_name)}\n"
        f"export ORCHARD_BRANCH={shlex.quote(branch)}\n"
        f"export ORCHARD_WORKTREE={shlex.quote(str(worktree))}\n"
        f"{extra_exports}"
        f"{quoted_cmd}\n"
        "EXIT_CODE=$?\n"
        'if [ "$EXIT_CODE" -eq 0 ]; then\n'
        f'  {cli} notify stopped "Agent exited cleanly (code 0)" '
        f"--task {shlex.quote(slug)} --quiet || true\n"
        "else\n"
        f'  {cli} notify blocked "Agent exited with code $EXIT_CODE" '
        f"--task {shlex.quote(slug)} || true\n"
        "fi\n"
        'echo ""\n'
        'echo "[orchard] Agent exited (code $EXIT_CODE). Press Enter or keep inspecting."\n'
        "exec bash\n"
    )
    launcher.write_text(script, encoding="utf-8")
    launcher.chmod(0o755)

    proc = subprocess.run(
        ["tmux", "new-session", "-d", "-s", session, "-c", str(worktree), str(launcher)],
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        raise AgentError(f"Failed to start tmux session {session!r}: {proc.stderr.strip()}")
    _configure_tmux_session_options(
        session,
        config_path=config.config_path,
        context=config.context,
    )
    return session


def set_terminal_title(title: str) -> None:
    """Update the terminal / Kitty tab title via OSC 2."""
    if os.isatty(1):
        try:
            os.write(1, f"\x1b]2;{title}\x07".encode())
        except OSError:
            pass


def _tmux_dq(value: str) -> str:
    """Escape a string for inclusion inside a tmux double-quoted command argument."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _tmux_run_shell_cmd(shell_cmd: str) -> str:
    return f'run-shell -b "{_tmux_dq(shell_cmd)}"'


def _configure_tmux_session_options(
    session: str,
    *,
    config_path: Path | None = None,
    context: str | None = None,
) -> None:
    """Set Orchard metadata and clipboard/passthrough options on a tmux session."""
    if config_path is not None:
        subprocess.run(
            ["tmux", "set-option", "-t", session, "@orchard_config", str(config_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    if context is not None:
        subprocess.run(
            ["tmux", "set-option", "-t", session, "@orchard_context", context],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    subprocess.run(
        ["tmux", "set-option", "-s", "set-clipboard", "on"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    subprocess.run(
        ["tmux", "set-option", "-w", "-t", session, "allow-passthrough", "on"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )


def _tmux_binding_is_user_custom(table: str, key: str) -> bool:
    proc = subprocess.run(
        ["tmux", "list-keys", "-T", table, key],
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return False
    return "paste --" not in proc.stdout


def _build_tmux_paste_bind_commands(
    *,
    orchard_bin: str,
    orch_bin: str | None = None,
) -> dict[tuple[str, str], list[str]]:
    """Build tmux bind-key commands for `prefix v`, `prefix C-v`, and `root C-v`.

    When `orch` is also installed on the same host/tmux server, the generated bindings
    dispatch `orchard-*` sessions to `orchard` and `orch-*` sessions to `orch` so both
    tools coexist on the shared tmux server without clobbering each other's Ctrl-V paste.
    """
    orchard_bin_sh = shlex.quote(orchard_bin)
    orchard_paste_shell = (
        f'{orchard_bin_sh} --config "#{{@orchard_config}}" paste --tmux-pane "#{{pane_id}}"'
    )
    orchard_ctrl_v_cond = (
        "#{&&:#{m:orchard-*,#{session_name}},"
        "#{!:#{m/r:^(vim|nvim|vi|nano|less)$,#{pane_current_command}}}}"
    )
    orchard_ctrl_v_shell = (
        f'{orchard_bin_sh} --config "#{{@orchard_config}}" paste --remote-only '
        f'--fallback-send-ctrl-v --tmux-pane "#{{pane_id}}"'
    )
    orchard_ctrl_v_run = _tmux_run_shell_cmd(orchard_ctrl_v_shell)

    if orch_bin:
        orch_bin_sh = shlex.quote(orch_bin)
        orch_paste_shell = (
            f'{orch_bin_sh} --config "#{{@orch_config}}" paste --tmux-pane "#{{pane_id}}"'
        )
        orch_prefix_cond = "#{&&:#{m:orch-*,#{session_name}},#{!=:#{@orch_config},}}"
        prefix_v_cmd = [
            "tmux",
            "bind-key",
            "v",
            "if-shell",
            "-F",
            orch_prefix_cond,
            _tmux_run_shell_cmd(orch_paste_shell),
            _tmux_run_shell_cmd(orchard_paste_shell),
        ]
        prefix_ctrl_v_cmd = [
            "tmux",
            "bind-key",
            "C-v",
            "if-shell",
            "-F",
            orch_prefix_cond,
            _tmux_run_shell_cmd(orch_paste_shell),
            _tmux_run_shell_cmd(orchard_paste_shell),
        ]
        orch_ctrl_v_cond = (
            "#{&&:#{m:orch-*,#{session_name}},"
            "#{!:#{m/r:^(vim|nvim|vi|nano|less)$,#{pane_current_command}}}}"
        )
        orch_ctrl_v_shell = (
            f'{orch_bin_sh} --config "#{{@orch_config}}" paste --remote-only '
            f'--fallback-send-ctrl-v --tmux-pane "#{{pane_id}}"'
        )
        orch_ctrl_v_run = _tmux_run_shell_cmd(orch_ctrl_v_shell)
        ctrl_v_fallback = (
            f'if-shell -F "{_tmux_dq(orch_ctrl_v_cond)}" '
            f'"{_tmux_dq(orch_ctrl_v_run)}" '
            '"send-keys C-v"'
        )
    else:
        prefix_v_cmd = ["tmux", "bind-key", "v", "run-shell", "-b", orchard_paste_shell]
        prefix_ctrl_v_cmd = ["tmux", "bind-key", "C-v", "run-shell", "-b", orchard_paste_shell]
        ctrl_v_fallback = "send-keys C-v"

    root_ctrl_v_cmd = [
        "tmux",
        "bind-key",
        "-n",
        "C-v",
        "if-shell",
        "-F",
        orchard_ctrl_v_cond,
        orchard_ctrl_v_run,
        ctrl_v_fallback,
    ]
    return {
        ("prefix", "v"): prefix_v_cmd,
        ("prefix", "C-v"): prefix_ctrl_v_cmd,
        ("root", "C-v"): root_ctrl_v_cmd,
    }


def _install_tmux_paste_bindings() -> None:
    orchard_bin = shutil.which("orchard") or "orchard"
    orch_bin = shutil.which("orch")
    commands = _build_tmux_paste_bind_commands(orchard_bin=orchard_bin, orch_bin=orch_bin)
    for (table, key), cmd in commands.items():
        if not _tmux_binding_is_user_custom(table, key):
            subprocess.run(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )


def attach_tmux(
    session: str,
    *,
    title: str | None = None,
    config_path: Path | None = None,
    context: str | None = None,
) -> int:
    if not tmux_session_exists(session):
        raise AgentError(f"tmux session {session!r} is not running")
    tab_title = title or session
    subprocess.run(
        ["tmux", "set-option", "-t", session, "set-titles", "on"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    subprocess.run(
        ["tmux", "set-option", "-t", session, "set-titles-string", tab_title],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    _configure_tmux_session_options(session, config_path=config_path, context=context)
    subprocess.run(
        ["tmux", "set-option", "-w", "-t", session, "window-size", "latest"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    _install_tmux_paste_bindings()
    set_terminal_title(tab_title)
    if os.environ.get("TMUX"):
        proc = subprocess.run(["tmux", "switch-client", "-t", session])
    else:
        proc = subprocess.run(["tmux", "attach-session", "-t", session])
    return proc.returncode
