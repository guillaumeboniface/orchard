"""Multi-context management so multiple isolated Orchard instances can coexist on one host."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

CONTEXT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
DEFAULT_CONTEXT_NAME = "default"
BASE_MOBILE_PORT = 8430  # Leaves 8420/8421 free for legacy/side-by-side orchestrators.


class ContextError(RuntimeError):
    """Raised when a context cannot be resolved, created, or modified."""


def sanitize_context_name(raw: str) -> str:
    name = raw.strip().lower()
    if not name or not CONTEXT_NAME_RE.match(name):
        raise ContextError(
            f"Invalid context name {raw!r}; use 1-32 lowercase letters, digits, hyphens, "
            "or underscores starting with a letter or digit."
        )
    return name


def config_home() -> Path:
    """Return the Orchard config root (~/.config/orchard or $ORCHARD_HOME)."""
    override = os.environ.get("ORCHARD_HOME", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return (base / "orchard").resolve()


def data_home() -> Path:
    """Return the Orchard data root (~/.local/share/orchard or $ORCHARD_DATA_HOME)."""
    override = os.environ.get("ORCHARD_DATA_HOME", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return (base / "orchard").resolve()


def contexts_dir() -> Path:
    return config_home() / "contexts"


def current_context_file() -> Path:
    return config_home() / "current"


def context_dir(name: str) -> Path:
    return contexts_dir() / sanitize_context_name(name)


def context_config_path(name: str) -> Path:
    return context_dir(name) / "config.toml"


def default_state_dir(name: str) -> Path:
    return data_home() / sanitize_context_name(name) / "state"


def default_worktrees_dir(name: str) -> Path:
    return data_home() / sanitize_context_name(name) / "worktrees"


def get_current_context_name() -> str:
    """Return the active default context name ($ORCHARD_CONTEXT, current file, or 'default')."""
    env_ctx = os.environ.get("ORCHARD_CONTEXT", "").strip()
    if env_ctx:
        return sanitize_context_name(env_ctx)
    cur_file = current_context_file()
    if cur_file.is_file():
        raw = cur_file.read_text(encoding="utf-8").strip()
        if raw:
            try:
                return sanitize_context_name(raw)
            except ContextError:
                pass
    return DEFAULT_CONTEXT_NAME


def set_current_context_name(name: str) -> str:
    clean = sanitize_context_name(name)
    cfg = context_config_path(clean)
    if not cfg.is_file():
        raise ContextError(
            f"Context {clean!r} does not exist (missing {cfg}). "
            f"Run `orchard context create {clean}` first."
        )
    cur_file = current_context_file()
    cur_file.parent.mkdir(parents=True, exist_ok=True)
    cur_file.write_text(f"{clean}\n", encoding="utf-8")
    return clean


@dataclass(frozen=True)
class ContextSummary:
    name: str
    config_path: Path
    state_dir: Path
    mobile_port: int
    repo_count: int
    is_current: bool


def list_contexts() -> list[ContextSummary]:
    root = contexts_dir()
    if not root.is_dir():
        return []
    current = get_current_context_name()
    summaries: list[ContextSummary] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        cfg_path = entry / "config.toml"
        if not entry.is_dir() or not cfg_path.is_file():
            continue
        name = entry.name
        port = BASE_MOBILE_PORT
        repo_count = 0
        state_dir = default_state_dir(name)
        try:
            raw = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
            port = int(raw.get("mobile", {}).get("port", BASE_MOBILE_PORT))
            repos = raw.get("repos", {})
            if isinstance(repos, dict):
                repo_count = len(repos)
            sd = raw.get("paths", {}).get("state_dir")
            if sd:
                state_dir = Path(os.path.expandvars(str(sd))).expanduser().resolve()
        except (OSError, ValueError, tomllib.TOMLDecodeError):
            pass
        summaries.append(
            ContextSummary(
                name=name,
                config_path=cfg_path,
                state_dir=state_dir,
                mobile_port=port,
                repo_count=repo_count,
                is_current=(name == current),
            )
        )
    return summaries


def allocate_mobile_port() -> int:
    """Pick the lowest unused even port pair (port, port+1) starting at BASE_MOBILE_PORT."""
    used: set[int] = set()
    for ctx in list_contexts():
        used.add(ctx.mobile_port)
        used.add(ctx.mobile_port + 1)
    port = BASE_MOBILE_PORT
    while port in used or (port + 1) in used:
        port += 2
    return port


def resolve_config_path(
    *,
    config_path: Path | str | None = None,
    context: str | None = None,
) -> tuple[Path, str]:
    """Resolve `(config_path, context_name)` from CLI args, env vars, current context, or CWD."""
    if config_path is not None and str(config_path).strip():
        resolved = Path(config_path).expanduser().resolve()
        inferred = _infer_context_from_path(resolved)
        return resolved, inferred

    if context is not None and context.strip():
        clean = sanitize_context_name(context)
        return context_config_path(clean), clean

    env_cfg = os.environ.get("ORCHARD_CONFIG", "").strip()
    if env_cfg:
        resolved = Path(env_cfg).expanduser().resolve()
        inferred = _infer_context_from_path(resolved)
        return resolved, inferred

    env_ctx = os.environ.get("ORCHARD_CONTEXT", "").strip()
    if env_ctx:
        clean = sanitize_context_name(env_ctx)
        return context_config_path(clean), clean

    # Local project orchard.toml in current directory if present and no context forced.
    cwd_cfg = Path.cwd() / "orchard.toml"
    if cwd_cfg.is_file():
        return cwd_cfg.resolve(), _infer_context_from_path(cwd_cfg.resolve())

    active = get_current_context_name()
    return context_config_path(active), active


def _infer_context_from_path(cfg_path: Path) -> str:
    """Infer context name from `<contexts_dir>/<name>/config.toml` or fallback to 'default'."""
    try:
        rel = cfg_path.resolve().relative_to(contexts_dir().resolve())
        if len(rel.parts) >= 2:
            return sanitize_context_name(rel.parts[0])
    except (ValueError, ContextError):
        pass
    return DEFAULT_CONTEXT_NAME


def _display_path(path: Path) -> str:
    home = Path.home().resolve()
    try:
        rel = path.resolve().relative_to(home)
        return f"~/{rel}"
    except ValueError:
        return str(path.resolve())


def default_protocol_template() -> str:
    """Return the bundled default agent protocol markdown text."""
    pkg_prompt = Path(__file__).resolve().parent / "prompts" / "default-protocol.md"
    if pkg_prompt.is_file():
        return pkg_prompt.read_text(encoding="utf-8")
    return (
        "# Orchard Agent Protocol\n\n"
        "You are running inside an ephemeral git worktree managed by `orchard`\n"
        "(context: `$ORCHARD_CONTEXT`, task: `$ORCHARD_TASK`, repo: `$ORCHARD_REPO`, "
        "branch: `$ORCHARD_BRANCH`).\n\n"
        "Report key state transitions with:\n"
        '- `orchard notify running "..."`\n'
        '- `orchard notify monitoring "..."`\n'
        '- `orchard notify needs_input "..."`\n'
        '- `orchard notify ready_for_visual "..."`\n'
        '- `orchard notify ready_for_review "..."`\n'
        '- `orchard notify blocked "..."`\n'
        '- `orchard notify done "..."`\n'
    )


def create_context(
    name: str,
    *,
    repo_name: str | None = None,
    repo_path: Path | None = None,
    default_agent: str = "claude",
    base_ref: str = "origin/main",
    mobile_port: int | None = None,
    set_current: bool = False,
    overwrite: bool = False,
) -> Path:
    """Scaffold a new isolated Orchard context directory and config.toml."""
    clean = sanitize_context_name(name)
    ctx_dir = context_dir(clean)
    cfg_path = context_config_path(clean)
    if cfg_path.exists() and not overwrite:
        raise ContextError(f"Context {clean!r} already exists at {cfg_path}")

    ctx_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = ctx_dir / "protocol.md"
    if not prompt_path.exists() or overwrite:
        prompt_path.write_text(default_protocol_template(), encoding="utf-8")

    port = allocate_mobile_port() if mobile_port is None else mobile_port
    st_dir = default_state_dir(clean)
    wt_dir = default_worktrees_dir(clean)

    default_repo_name = ""
    repo_block = ""
    if repo_path is not None:
        resolved_repo = repo_path.expanduser().resolve()
        if not (resolved_repo / ".git").exists():
            raise ContextError(f"Not a git repository (missing .git): {resolved_repo}")
        default_repo_name = (repo_name or resolved_repo.name).strip().lower()
        default_repo_name = re.sub(r"[^a-z0-9_-]+", "-", default_repo_name).strip("-") or "main"
        repo_block = (
            f"\n[repos.{default_repo_name}]\n"
            f'path = "{_display_path(resolved_repo)}"\n'
            f'base_ref = "{base_ref}"\n'
            f'protocol_prompt = "{_display_path(prompt_path)}"\n'
        )

    toml_content = f"""# Orchard context: {clean}
# Machine-local overrides can be placed in a sibling `config.local.toml`.

[context]
name = "{clean}"

[paths]
worktrees_dir = "{_display_path(wt_dir)}"
state_dir = "{_display_path(st_dir)}"
protocol_prompt = "{_display_path(prompt_path)}"

[defaults]
repo = "{default_repo_name}"
agent = "{default_agent}"
base_ref = "{base_ref}"
branch_prefix = "orchard"
lease_ttl_minutes = 30
stale_waiter_seconds = 120
idle_attention_seconds = 90

[cgroups]
enabled = true
agent_memory_high = "2.5G"
agent_memory_max = "4G"

[mobile]
enabled = false
host = "tailscale"
port = {port}
token = ""

[clipboard]
# Optional SSH host alias for pasting screenshots/text from a remote Linux desktop inside tmux.
# Set in `config.local.toml` for machine-local overrides (or export ORCHARD_CLIPBOARD_SSH_HOST).
# remote_ssh_host = "linux"

[hooks]
# post_worktree_create = ""
# pre_worktree_remove = ""
# on_spawn = ""
# on_notify = ""
# on_archive = ""
# on_resume = ""
# on_purge = ""
{repo_block}"""

    # Validate before writing.
    tomllib.loads(toml_content)
    cfg_path.write_text(toml_content, encoding="utf-8")

    if set_current or not current_context_file().exists():
        set_current_context_name(clean)

    return cfg_path


def remove_context(name: str) -> bool:
    """Delete a context's configuration directory (does not delete git repos)."""
    clean = sanitize_context_name(name)
    ctx_dir = context_dir(clean)
    if not ctx_dir.is_dir():
        return False
    import shutil

    shutil.rmtree(ctx_dir)
    cur = current_context_file()
    if cur.is_file() and cur.read_text(encoding="utf-8").strip() == clean:
        cur.unlink(missing_ok=True)
    return True
