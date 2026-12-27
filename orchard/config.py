"""Typed configuration loader for Orchard with multi-context namespace isolation."""

from __future__ import annotations

import os
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from orchard.contexts import (
    BASE_MOBILE_PORT,
    DEFAULT_CONTEXT_NAME,
    default_state_dir,
    default_worktrees_dir,
    resolve_config_path,
    sanitize_context_name,
)


def _expand(value: str) -> Path:
    return Path(os.path.expandvars(value)).expanduser().resolve()


def parse_duration_seconds(raw: str | int | float) -> float:
    """Parse a duration like '30s', '3m', '4h', '1d' or raw seconds into float seconds."""
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val <= 0:
            raise ValueError(f"Duration must be positive, got {raw!r}")
        return val
    text = str(raw).strip().lower()
    if not text:
        raise ValueError("Empty duration")
    multipliers = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
    unit = text[-1]
    if unit in multipliers:
        num_str = text[:-1].strip()
        mult = multipliers[unit]
    else:
        num_str = text
        mult = 1.0
    try:
        val = float(num_str) * mult
    except ValueError as exc:
        raise ValueError(f"Invalid duration {raw!r}; expected e.g. '3m', '1h', '30s'") from exc
    if val <= 0:
        raise ValueError(f"Duration must be positive, got {raw!r}")
    return val


@dataclass(frozen=True)
class PathsConfig:
    worktrees_dir: Path
    state_dir: Path
    protocol_prompt: Path | None = None
    env_local: Path | None = None

    @property
    def broker_dir(self) -> Path:
        return self.state_dir / "broker"

    @property
    def tasks_dir(self) -> Path:
        return self.state_dir / "tasks"

    @property
    def archive_dir(self) -> Path:
        return self.state_dir / "archive"

    @property
    def monitors_dir(self) -> Path:
        return self.state_dir / "monitors"

    @property
    def attachments_dir(self) -> Path:
        return self.state_dir / "attachments"


@dataclass(frozen=True)
class CgroupsConfig:
    enabled: bool = True
    agent_memory_high: str = "2.5G"
    agent_memory_max: str = "4G"
    slot_memory_max: str = ""


@dataclass(frozen=True)
class DefaultsConfig:
    repo: str = ""
    agent: str = "claude"
    base_ref: str = "origin/main"
    branch_prefix: str = "orchard"
    lease_ttl_minutes: int = 30
    stale_waiter_seconds: int = 120
    idle_attention_seconds: int = 90
    env: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class HooksConfig:
    post_worktree_create: str = ""
    pre_worktree_remove: str = ""
    on_spawn: str = ""
    on_notify: str = ""
    on_archive: str = ""
    on_resume: str = ""
    on_purge: str = ""

    def get(self, name: str) -> str:
        return str(getattr(self, name, "") or "")


@dataclass(frozen=True)
class ActionConfig:
    name: str
    command: str
    label: str = ""
    pool: str = ""
    detach: bool = False


@dataclass(frozen=True)
class CustomAgentConfig:
    name: str
    command: tuple[str, ...]
    resume_command: tuple[str, ...] = ()
    prompt_mode: str = "arg"  # "arg" | "flag"
    prompt_flag: str = ""


@dataclass(frozen=True)
class RepoConfig:
    name: str
    path: Path
    base_ref: str = "origin/main"
    env_local: Path | None = None
    protocol_prompt: Path | None = None
    env: dict[str, str] = field(default_factory=dict)
    hooks: HooksConfig = field(default_factory=HooksConfig)


@dataclass(frozen=True)
class SlotConfig:
    name: str
    ssh_host: str = ""  # empty or "local"/"localhost" = local execution
    workdir: str = ""  # optional remote/local working directory
    memory_max: str = ""  # optional cgroup MemoryMax override
    env: dict[str, str] = field(default_factory=dict)

    @property
    def is_remote(self) -> bool:
        clean = self.ssh_host.strip()
        return bool(clean and clean not in ("local", "localhost"))


@dataclass(frozen=True)
class PeerConfig:
    name: str
    ssh_host: str
    orchard_bin: str = "orchard"
    orchard_context: str = ""
    orchard_config: str = ""


@dataclass(frozen=True)
class ClipboardConfig:
    remote_ssh_host: str = ""  # optional SSH host for remote Linux desktop clipboard fallback
    display: str = ""  # optional X11/Wayland display override on the remote Linux desktop

    @property
    def effective_remote_ssh_host(self) -> str:
        host = self.remote_ssh_host.strip()
        if host:
            return host
        return os.environ.get("ORCHARD_CLIPBOARD_SSH_HOST", "").strip()


@dataclass(frozen=True)
class MobileConfig:
    enabled: bool = False
    host: str = "tailscale"  # "tailscale" (auto-detect 100.x.y.z) or explicit bind IP/host
    port: int = BASE_MOBILE_PORT
    preview_port: int | None = None  # separate origin for /preview/ (default: port + 1)
    token: str = ""

    @property
    def effective_preview_port(self) -> int:
        if self.preview_port is not None:
            return self.preview_port
        if self.port == 0:
            return 0
        return self.port + 1 if self.port < 65535 else BASE_MOBILE_PORT + 1


@dataclass(frozen=True)
class MonitorConfig:
    name: str
    schedule: str = "5m"
    kind: str = "script"  # "builtin" | "script"
    action: str = "spawn"  # "spawn" | "wake" | "alert"
    mode: str = "observe"  # "observe" | "active"
    enabled: bool = True
    repo: str = ""
    gh_repo: str = ""
    agent: str = ""
    command: str = ""
    builtin: str = ""
    prompt: str = ""
    workflow: str = ""
    branch: str = "main"
    labels: tuple[str, ...] = ()
    exclude_labels: tuple[str, ...] = ()
    exclude_title_prefix: str = ""
    max_active_tasks: int = 1
    cooldown_hours: float = 4.0
    max_spawns_per_day: int = 3
    auto_cleanup_on_done: str = ""  # "" | "archive" | "purge"
    window: str = "6h"

    @property
    def interval_seconds(self) -> float:
        return parse_duration_seconds(self.schedule)


@dataclass(frozen=True)
class OrchardConfig:
    context: str
    paths: PathsConfig
    cgroups: CgroupsConfig = field(default_factory=CgroupsConfig)
    defaults: DefaultsConfig = field(default_factory=DefaultsConfig)
    hooks: HooksConfig = field(default_factory=HooksConfig)
    actions: dict[str, ActionConfig] = field(default_factory=dict)
    agents: dict[str, CustomAgentConfig] = field(default_factory=dict)
    pools: dict[str, list[str]] = field(default_factory=dict)
    slots: dict[str, SlotConfig] = field(default_factory=dict)
    repos: dict[str, RepoConfig] = field(default_factory=dict)
    monitors: dict[str, MonitorConfig] = field(default_factory=dict)
    peers: dict[str, PeerConfig] = field(default_factory=dict)
    mobile: MobileConfig = field(default_factory=MobileConfig)
    clipboard: ClipboardConfig = field(default_factory=ClipboardConfig)
    config_path: Path = Path("config.toml")
    local_config_path: Path | None = None

    # --- Context-isolated namespace helpers ---

    @property
    def tmux_prefix(self) -> str:
        return f"orchard-{self.context}-"

    @property
    def monitor_tmux_prefix(self) -> str:
        return f"orchard-{self.context}-mon-"

    @property
    def systemd_unit_prefix(self) -> str:
        return f"orchard-{self.context}"

    @property
    def launchd_label_prefix(self) -> str:
        return f"dev.orchard.{self.context}"

    @property
    def mobile_cookie_name(self) -> str:
        safe = self.context.replace("-", "_")
        return f"orchard_{safe}_mobile_token"

    @property
    def preview_cookie_name(self) -> str:
        safe = self.context.replace("-", "_")
        return f"orchard_{safe}_preview_token"

    def archive_wip_ref(self, slug: str) -> str:
        return f"refs/orchard/{self.context}/archive/{slug}"

    def transfer_ref(self, slug: str, transfer_id: str, kind: str, *, export: bool = False) -> str:
        bucket = "transfer-export" if export else "transfer"
        return f"refs/orchard/{self.context}/{bucket}/{slug}/{transfer_id}/{kind}"

    # --- Resource / repo / peer lookups ---

    def pool_slots(self, pool: str) -> list[str]:
        if pool not in self.pools:
            known = ", ".join(sorted(self.pools)) or "(none)"
            raise KeyError(f"Unknown pool {pool!r}. Known pools: {known}")
        return list(self.pools[pool])

    def slot_config(self, slot: str) -> SlotConfig:
        if slot in self.slots:
            return self.slots[slot]
        return SlotConfig(name=slot)

    def is_slot_remote(self, slot: str | SlotConfig) -> bool:
        sc = self.slot_config(slot) if isinstance(slot, str) else slot
        return sc.is_remote

    def remote_hosts(self) -> list[str]:
        seen: set[str] = set()
        result: list[str] = []
        for sc in self.slots.values():
            if sc.is_remote and sc.ssh_host not in seen:
                seen.add(sc.ssh_host)
                result.append(sc.ssh_host)
        for peer in self.peers.values():
            if peer.ssh_host and peer.ssh_host not in seen:
                seen.add(peer.ssh_host)
                result.append(peer.ssh_host)
        return result

    def default_repo_name(self) -> str:
        if self.defaults.repo and self.defaults.repo in self.repos:
            return self.defaults.repo
        if self.defaults.repo and not self.repos:
            return self.defaults.repo
        if self.repos:
            return next(iter(self.repos))
        raise KeyError(
            "No repositories configured in this context. "
            "Run `orchard repo add <name> <path>` to register one."
        )

    def repo_config(self, repo: str | None = None) -> RepoConfig:
        name = repo or self.default_repo_name()
        if name in self.repos:
            return self.repos[name]
        known = ", ".join(sorted(self.repos)) or "(none)"
        raise KeyError(f"Unknown repo {name!r}. Known repos: {known}")

    def repo_names(self) -> list[str]:
        return list(self.repos.keys())

    def merged_env(self, repo: str | None = None) -> dict[str, str]:
        env = dict(self.defaults.env)
        if repo and repo in self.repos:
            env.update(self.repos[repo].env)
        return env

    def known_peers(self) -> list[PeerConfig]:
        result: list[PeerConfig] = []
        seen_hosts: set[str] = set()
        seen_names: set[str] = set()
        for peer in self.peers.values():
            host = peer.ssh_host.strip()
            if not host or host in ("local", "localhost"):
                continue
            if peer.name in seen_names or host in seen_hosts:
                continue
            seen_names.add(peer.name)
            seen_hosts.add(host)
            result.append(peer)
        return result

    def resolve_peer(self, peer: str) -> PeerConfig:
        clean = peer.strip()
        if not clean or clean in ("local", "localhost"):
            raise ValueError(f"Invalid transfer peer {peer!r}; specify a remote peer or SSH host.")
        if clean in self.peers:
            return self.peers[clean]
        return PeerConfig(name=clean, ssh_host=clean, orchard_context=self.context)


def local_config_path(config_path: Path) -> Path | None:
    if config_path.name.endswith(".local.toml") or config_path.suffix != ".toml":
        return None
    return config_path.with_suffix(".local.toml")


def _deep_merge_toml(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = dict(base)
    for key, val in override.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(val, dict):
            merged[key] = _deep_merge_toml(merged[key], val)
        else:
            merged[key] = val
    return merged


def _parse_hooks(raw: dict[str, Any] | None) -> HooksConfig:
    if not isinstance(raw, dict):
        return HooksConfig()
    return HooksConfig(
        post_worktree_create=str(raw.get("post_worktree_create", "")),
        pre_worktree_remove=str(raw.get("pre_worktree_remove", "")),
        on_spawn=str(raw.get("on_spawn", "")),
        on_notify=str(raw.get("on_notify", "")),
        on_archive=str(raw.get("on_archive", "")),
        on_resume=str(raw.get("on_resume", "")),
        on_purge=str(raw.get("on_purge", "")),
    )


def _parse_env(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items()}


def load_config(
    path: Path | str | None = None,
    *,
    context: str | None = None,
    include_local: bool = True,
) -> OrchardConfig:
    cfg_path, inferred_context = resolve_config_path(config_path=path, context=context)
    if not cfg_path.is_file():
        raise FileNotFoundError(
            f"Orchard config not found: {cfg_path}\n"
            f"Run `orchard init {inferred_context}` to create it."
        )

    raw: dict[str, Any] = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    loaded_local_path: Path | None = None
    if include_local:
        candidate = local_config_path(cfg_path)
        if candidate is not None and candidate.is_file():
            local_raw = tomllib.loads(candidate.read_text(encoding="utf-8"))
            raw = _deep_merge_toml(raw, local_raw)
            loaded_local_path = candidate

    ctx_raw = raw.get("context", {})
    raw_ctx_name = str(ctx_raw.get("name", "")).strip() if isinstance(ctx_raw, dict) else ""
    ctx_name = sanitize_context_name(raw_ctx_name or inferred_context or DEFAULT_CONTEXT_NAME)

    paths_raw = raw.get("paths", {})
    proto_raw = paths_raw.get("protocol_prompt")
    env_local_raw = paths_raw.get("env_local")
    paths = PathsConfig(
        worktrees_dir=_expand(
            str(paths_raw.get("worktrees_dir", str(default_worktrees_dir(ctx_name))))
        ),
        state_dir=_expand(str(paths_raw.get("state_dir", str(default_state_dir(ctx_name))))),
        protocol_prompt=_expand(str(proto_raw)) if proto_raw else None,
        env_local=_expand(str(env_local_raw)) if env_local_raw else None,
    )

    cg_raw = raw.get("cgroups", {})
    cgroups = CgroupsConfig(
        enabled=bool(cg_raw.get("enabled", True)),
        agent_memory_high=str(cg_raw.get("agent_memory_high", "2.5G")),
        agent_memory_max=str(cg_raw.get("agent_memory_max", "4G")),
        slot_memory_max=str(cg_raw.get("slot_memory_max", "")),
    )

    def_raw = raw.get("defaults", {})
    defaults = DefaultsConfig(
        repo=str(def_raw.get("repo", "")).strip(),
        agent=str(def_raw.get("agent", "claude")).strip() or "claude",
        base_ref=str(def_raw.get("base_ref", "origin/main")).strip() or "origin/main",
        branch_prefix=str(def_raw.get("branch_prefix", "orchard")).strip().strip("/") or "orchard",
        lease_ttl_minutes=int(def_raw.get("lease_ttl_minutes", 30)),
        stale_waiter_seconds=int(def_raw.get("stale_waiter_seconds", 120)),
        idle_attention_seconds=int(def_raw.get("idle_attention_seconds", 90)),
        env=_parse_env(def_raw.get("env")),
    )

    hooks = _parse_hooks(raw.get("hooks"))

    actions: dict[str, ActionConfig] = {}
    for act_name, act_body in raw.get("actions", {}).items():
        if not isinstance(act_body, dict) or not act_body.get("command"):
            continue
        actions[act_name] = ActionConfig(
            name=act_name,
            command=str(act_body["command"]),
            label=str(act_body.get("label", act_name)),
            pool=str(act_body.get("pool", "")),
            detach=bool(act_body.get("detach", False)),
        )

    agents: dict[str, CustomAgentConfig] = {}
    for ag_name, ag_body in raw.get("agents", {}).items():
        if not isinstance(ag_body, dict) or not ag_body.get("command"):
            continue
        cmd_raw = ag_body["command"]
        cmd = tuple(str(x) for x in cmd_raw) if isinstance(cmd_raw, list) else (str(cmd_raw),)
        res_raw = ag_body.get("resume_command", [])
        res = tuple(str(x) for x in res_raw) if isinstance(res_raw, list) else (str(res_raw),)
        agents[ag_name] = CustomAgentConfig(
            name=ag_name,
            command=cmd,
            resume_command=res,
            prompt_mode=str(ag_body.get("prompt_mode", "arg")),
            prompt_flag=str(ag_body.get("prompt_flag", "")),
        )

    pools: dict[str, list[str]] = {}
    for pool_name, pool_body in raw.get("pools", {}).items():
        pools[pool_name] = [str(s) for s in pool_body.get("slots", [])]

    slots: dict[str, SlotConfig] = {}
    for slot_name, slot_body in raw.get("slots", {}).items():
        slots[slot_name] = SlotConfig(
            name=slot_name,
            ssh_host=str(slot_body.get("ssh_host", "")).strip(),
            workdir=str(slot_body.get("workdir", "")).strip(),
            memory_max=str(slot_body.get("memory_max", "")).strip(),
            env=_parse_env(slot_body.get("env")),
        )

    repos: dict[str, RepoConfig] = {}
    for repo_name, repo_body in raw.get("repos", {}).items():
        env_raw = repo_body.get("env_local")
        repo_proto = repo_body.get("protocol_prompt")
        repos[repo_name] = RepoConfig(
            name=repo_name,
            path=_expand(str(repo_body["path"])),
            base_ref=str(repo_body.get("base_ref", defaults.base_ref)),
            env_local=_expand(str(env_raw)) if env_raw else paths.env_local,
            protocol_prompt=_expand(str(repo_proto)) if repo_proto else paths.protocol_prompt,
            env=_parse_env(repo_body.get("env")),
            hooks=_parse_hooks(repo_body.get("hooks")),
        )

    monitors: dict[str, MonitorConfig] = {}
    for mon_name, mon_body in raw.get("monitors", {}).items():
        schedule = str(mon_body.get("schedule", "5m"))
        parse_duration_seconds(schedule)
        mode_raw = str(mon_body.get("mode", "observe")).strip().lower()
        if mode_raw == "spawn":
            mode_raw = "active"
        if mode_raw not in ("observe", "active"):
            raise ValueError(
                f"Monitor {mon_name!r} has invalid mode {mode_raw!r}; "
                "expected 'observe' or 'active'"
            )
        action_raw = str(mon_body.get("action", "spawn")).strip().lower()
        if action_raw not in ("spawn", "wake", "alert"):
            raise ValueError(
                f"Monitor {mon_name!r} has invalid action {action_raw!r}; "
                "expected 'spawn', 'wake', or 'alert'"
            )
        cleanup_raw = str(mon_body.get("auto_cleanup_on_done", "")).strip().lower()
        if cleanup_raw not in ("", "archive", "purge"):
            raise ValueError(
                f"Monitor {mon_name!r} has invalid auto_cleanup_on_done {cleanup_raw!r}; "
                "expected '', 'archive', or 'purge'"
            )
        monitors[mon_name] = MonitorConfig(
            name=mon_name,
            schedule=schedule,
            kind=str(mon_body.get("kind", "builtin" if mon_body.get("builtin") else "script")),
            action=action_raw,
            mode=mode_raw,
            enabled=bool(mon_body.get("enabled", True)),
            repo=str(mon_body.get("repo", defaults.repo)),
            gh_repo=str(mon_body.get("gh_repo", "")),
            agent=str(mon_body.get("agent", defaults.agent)),
            command=str(mon_body.get("command", "")),
            builtin=str(mon_body.get("builtin", "")),
            prompt=str(mon_body.get("prompt", "")),
            workflow=str(mon_body.get("workflow", "")),
            branch=str(mon_body.get("branch", "main")),
            labels=tuple(str(x) for x in mon_body.get("labels", [])),
            exclude_labels=tuple(str(x) for x in mon_body.get("exclude_labels", [])),
            exclude_title_prefix=str(mon_body.get("exclude_title_prefix", "")),
            max_active_tasks=int(mon_body.get("max_active_tasks", 1)),
            cooldown_hours=float(mon_body.get("cooldown_hours", 4.0)),
            max_spawns_per_day=int(mon_body.get("max_spawns_per_day", 3)),
            auto_cleanup_on_done=cleanup_raw,
            window=str(mon_body.get("window", "6h")),
        )

    peers: dict[str, PeerConfig] = {}
    for peer_name, peer_body in raw.get("peers", {}).items():
        ssh_host = str(peer_body.get("ssh_host", peer_name)).strip()
        if not ssh_host or ssh_host in ("local", "localhost"):
            raise ValueError(f"Peer {peer_name!r} must specify a remote ssh_host")
        peers[peer_name] = PeerConfig(
            name=peer_name,
            ssh_host=ssh_host,
            orchard_bin=str(peer_body.get("orchard_bin", "orchard")).strip() or "orchard",
            orchard_context=str(peer_body.get("orchard_context", ctx_name)).strip(),
            orchard_config=str(peer_body.get("orchard_config", "")).strip(),
        )

    mobile_raw = raw.get("mobile", {})
    mobile_port = int(mobile_raw.get("port", BASE_MOBILE_PORT))
    if not (0 <= mobile_port <= 65535):
        raise ValueError(f"Invalid [mobile].port {mobile_port!r}; expected 0..65535")
    preview_port_raw = mobile_raw.get("preview_port")
    preview_port: int | None = None
    if preview_port_raw is not None:
        preview_port = int(preview_port_raw)
        if not (0 <= preview_port <= 65535):
            raise ValueError(f"Invalid [mobile].preview_port {preview_port!r}; expected 0..65535")
    mobile = MobileConfig(
        enabled=bool(mobile_raw.get("enabled", False)),
        host=str(mobile_raw.get("host", "tailscale")).strip() or "tailscale",
        port=mobile_port,
        preview_port=preview_port,
        token=str(mobile_raw.get("token", "")),
    )

    clip_raw = raw.get("clipboard", {})
    clipboard = ClipboardConfig(
        remote_ssh_host=str(clip_raw.get("remote_ssh_host", "")).strip(),
        display=str(clip_raw.get("display", "")).strip(),
    )

    return OrchardConfig(
        context=ctx_name,
        paths=paths,
        cgroups=cgroups,
        defaults=defaults,
        hooks=hooks,
        actions=actions,
        agents=agents,
        pools=pools,
        slots=slots,
        repos=repos,
        monitors=monitors,
        peers=peers,
        mobile=mobile,
        clipboard=clipboard,
        config_path=cfg_path,
        local_config_path=loaded_local_path,
    )


def add_repo_to_config(
    config: OrchardConfig,
    name: str,
    repo_path: Path,
    *,
    base_ref: str = "origin/main",
    env_local: Path | None = None,
    protocol_prompt: Path | None = None,
) -> RepoConfig:
    """Append a new [repos.<name>] entry to config.toml and validate it parses cleanly."""
    clean_name = name.strip().lower()
    if not clean_name or not all(c.isalnum() or c in "-_" for c in clean_name):
        raise ValueError(
            f"Invalid repo name {name!r}; use lowercase letters, digits, hyphens, or underscores."
        )
    if clean_name in config.repos:
        raise ValueError(f"Repo {clean_name!r} is already configured in {config.config_path}")

    resolved_path = repo_path.expanduser().resolve()
    if not (resolved_path / ".git").exists():
        raise ValueError(f"Not a git repository (missing .git): {resolved_path}")

    def _display_path(p: Path) -> str:
        home = Path.home().resolve()
        try:
            rel = p.resolve().relative_to(home)
            return f"~/{rel}"
        except ValueError:
            return str(p.resolve())

    lines = [
        "",
        f"[repos.{clean_name}]",
        f'path = "{_display_path(resolved_path)}"',
        f'base_ref = "{base_ref}"',
    ]
    if env_local is not None:
        lines.append(f'env_local = "{_display_path(env_local.expanduser().resolve())}"')
    if protocol_prompt is not None:
        lines.append(f'protocol_prompt = "{_display_path(protocol_prompt.expanduser().resolve())}"')
    block = "\n".join(lines) + "\n"

    existing = config.config_path.read_text(encoding="utf-8")
    updated = existing.rstrip("\n") + "\n" + block
    tomllib.loads(updated)
    config.config_path.write_text(updated, encoding="utf-8")

    return load_config(config.config_path).repo_config(clean_name)


def default_projects_dir(config: OrchardConfig) -> Path:
    """Infer parent projects directory from existing repos, falling back to ~/projects."""
    if config.defaults.repo and config.defaults.repo in config.repos:
        return config.repos[config.defaults.repo].path.parent
    if config.repos:
        return next(iter(config.repos.values())).path.parent
    return (Path.home() / "projects").resolve()


def detect_default_base_ref(repo_path: Path) -> str:
    for candidate in ("origin/main", "origin/master", "main", "master"):
        proc = subprocess.run(
            ["git", "-C", str(repo_path), "rev-parse", "--verify", "--quiet", candidate],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if proc.returncode == 0:
            return candidate
    return "HEAD"


def init_git_repository(repo_path: Path, *, name: str) -> None:
    """Create *repo_path* (if needed), run `git init -b main`, and ensure at least one commit."""
    repo_path.mkdir(parents=True, exist_ok=True)
    if not (repo_path / ".git").exists():
        proc = subprocess.run(
            ["git", "init", "-b", "main"],
            cwd=repo_path,
            text=True,
            capture_output=True,
        )
        if proc.returncode != 0:
            raise ValueError(f"git init failed: {proc.stderr.strip()}")
    has_head = subprocess.run(
        ["git", "-C", str(repo_path), "rev-parse", "--verify", "--quiet", "HEAD"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if has_head.returncode != 0:
        readme = repo_path / "README.md"
        if not readme.exists():
            readme.write_text(f"# {name}\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo_path), "add", "-A"], check=False, capture_output=True)
        proc = subprocess.run(
            ["git", "-C", str(repo_path), "commit", "--allow-empty", "-m", "Initial commit"],
            text=True,
            capture_output=True,
        )
        if proc.returncode != 0:
            raise ValueError(f"Initial git commit failed: {proc.stderr.strip()}")


def create_and_register_repo(
    config: OrchardConfig,
    name: str,
    *,
    path: Path | None = None,
    base_ref: str | None = None,
    env_local: Path | None = None,
    protocol_prompt: Path | None = None,
    github_visibility: str = "",  # "" | "private" | "public"
    github_repo: str = "",
    description: str = "",
) -> tuple[RepoConfig, str]:
    """Create, git-init, optionally publish to GitHub, and register a new repo in config."""
    clean_name = name.strip().lower()
    if not clean_name or not all(c.isalnum() or c in "-_" for c in clean_name):
        raise ValueError(
            f"Invalid repo name {name!r}; use lowercase letters, digits, hyphens, or underscores."
        )
    if clean_name in config.repos:
        raise ValueError(f"Repo {clean_name!r} is already configured in {config.config_path}")

    repo_path = (
        path.expanduser().resolve()
        if path is not None
        else (default_projects_dir(config) / clean_name).resolve()
    )
    init_git_repository(repo_path, name=clean_name)

    gh_note = ""
    if github_visibility in ("private", "public"):
        gh_cmd = [
            "gh",
            "repo",
            "create",
            github_repo.strip() or clean_name,
            f"--{github_visibility}",
            "--source",
            str(repo_path),
            "--remote",
            "origin",
            "--push",
        ]
        if description.strip():
            gh_cmd.extend(["--description", description.strip()])
        proc = subprocess.run(gh_cmd, text=True, capture_output=True)
        if proc.returncode != 0:
            raise ValueError(f"gh repo create failed: {proc.stderr.strip()}")
        gh_note = proc.stdout.strip()

    eff_base = base_ref or detect_default_base_ref(repo_path)
    added = add_repo_to_config(
        config,
        clean_name,
        repo_path,
        base_ref=eff_base,
        env_local=env_local,
        protocol_prompt=protocol_prompt,
    )
    return added, gh_note
