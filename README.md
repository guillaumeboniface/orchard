# Orchard (`orchard`)

A lightweight, **multi-context**, resource-aware multi-agent git worktree orchestrator for terminal coding agents (`claude`, `codex`, `agy`, or custom CLI agents).

Run multiple completely isolated orchestrator instances side-by-side on the same machine — e.g. one context for work (`work`) and another for personal projects (`personal`), or alongside an existing legacy orchestrator — with zero collisions across tmux sessions, systemd/launchd timers, mobile ports, auth cookies, or git refs.

## Key Features

- **First-class multi-context isolation:** Switch or target contexts with `-c <name>` / `ORCHARD_CONTEXT=<name>` / `orchard context use <name>`. Every context automatically namespaces its state directory, worktrees, tmux sessions (`orchard-<ctx>-<slug>`), cgroup scopes, systemd/launchd services, HTTP cookies, git WIP/transfer refs, and auto-allocated mobile/preview ports.
- **Ephemeral git worktrees + archive/resume:** Spawns lean `slot-NN` git worktrees with `GIT_LFS_SKIP_SMUDGE=1`. Archiving frees RAM and removes the worktree while preserving the branch, uncommitted WIP (stored in a context-namespaced git ref), and full agent conversation ID for one-key resume.
- **Pluggable agents & cgroup memory caps:** Built-in adapters for `claude` (with automatic `Stop`/`Notification` hooks), `codex`, and `agy`, plus custom `[agents.*]` definitions. Optional `systemd-run --user --scope` memory limits on Linux.
- **Live attention TUI (`orchard tui`):** Auto-detects when agents are waiting for input, stuck at trust/confirmation modals, or actively working. Includes Inbox, searchable Archive, Monitors, Pools, Transfer push/pull, and Kitty/Ghostty OSC 5522 + Wayland/X11/macOS/SSH screenshot & text paste.
- **Tailscale-only Mobile PWA & isolated static previews (`orchard mobile` / `orchard preview`):** Full TUI parity from your phone/tablet over Tailscale (never binds `0.0.0.0`), live ANSI terminal over SSE, photo/screenshot upload, and a separate-origin preview server for HTML/image demos.
- **Always-on periodic monitors (`orchard monitors` / `orchard tick`):** Built-in `github_workflow`, `github_issues`, `dependabot_prs`, `triage`, `scheduled_skill`, and custom `script` monitors with observe/active modes, rate limits, cooldowns, and one-command systemd/launchd timer installation.
- **Cross-machine task transfer (`orchard transfer`):** Move active or archived tasks (branch, WIP, untracked files, and native `claude`/`codex`/`agy` conversation history with workspace path rewriting) between machines over SSH.
- **Fixed-slot resource pool broker (`orchard run --pool <name>`):** File-locked FIFO/priority slot leasing with shared-slot mutual exclusion, local or remote SSH execution, and automatic stale-lease reaping.
- **Lifecycle hooks & custom actions (`[hooks]`, `[actions.*]`):** Plug in project-specific setup, teardown, desktop/webhook notifications, or custom commands without modifying Orchard core.

## Installation

```bash
uv tool install --editable /path/to/orchard
```

Or run directly:

```bash
uv run --project /path/to/orchard orchard --help
```

## Quick Start

```bash
# 1. Initialize a context (e.g. "personal") and register your first repo
orchard init personal --repo ~/projects/my-app --agent claude

# 2. Spawn an agent in an isolated worktree + tmux session
orchard spawn fix-auth "Fix token refresh race condition" --attach

# 3. Open the live TUI (optionally with the Tailscale mobile PWA)
orchard tui
orchard tui --mobile
```

### Running Multiple Contexts Side-by-Side

```bash
# Create a second isolated context (automatically assigned non-overlapping ports)
orchard context create side-projects --repo ~/projects/cool-tool

# List all contexts
orchard context list

# Target a context per command (or set ORCHARD_CONTEXT=side-projects)
orchard -c personal tui
orchard -c side-projects tui

# Or switch your default context
orchard context use side-projects
```

Every context gets its own:
- Config: `~/.config/orchard/contexts/<ctx>/config.toml` (+ optional gitignored `config.local.toml`)
- State & worktrees: `~/.local/share/orchard/<ctx>/{state,worktrees}`
- tmux sessions: `orchard-<ctx>-<slug>` and `orchard-<ctx>-mon-<name>`
- Mobile & preview ports: auto-allocated pairs starting at `8430/8431`, `8432/8433`, ...
- Auth cookies: `orchard_<ctx>_mobile_token`, `orchard_<ctx>_preview_token`
- Services/timers: `orchard-<ctx>-{tick,mobile}.service` (Linux) / `dev.orchard.<ctx>.{tick,mobile}` (macOS)
- Git refs: `refs/orchard/<ctx>/archive/<slug>` and `refs/orchard/<ctx>/transfer/...`

## Core Commands

```bash
# Contexts & repos
orchard init [<context>] [--repo <path>] [--agent <name>]
orchard context list | create <name> | use <name> | show | rm <name>
orchard repo list | add <name> <path> [--init] | new <name> [path] [--private|--public]

# Task lifecycle
orchard spawn <slug> "<prompt>" [--repo <name>] [--agent claude|codex|agy] [--attach]
orchard inbox [--attention]
orchard attach <slug>
orchard rm <slug> [--force] [--purge]
orchard archive [query...]
orchard resume <slug> [--attach]
orchard notify <status> [message]
orchard action <action-name> <slug>

# Live TUI, Mobile PWA & Static Previews
orchard tui [--mobile] [--no-remote]
orchard mobile [serve|url|install-service]
orchard preview <path> [--name <slug>] [--copy] [--notify "Check shots"]
orchard preview ls | rm <name>

# Resource pools & maintenance
orchard run --pool <pool> -- <command...>
orchard lease status | acquire | release
orchard stats
orchard reap

# Periodic monitors
orchard monitors [list|run|pause|resume|mode|reset|logs|attach|install-timer]
orchard tick

# Cross-machine transfer
orchard transfer <slug> <peer>
orchard transfer <slug> --from <peer> [--attach]
```

## Configuration

See [config.example.toml](config.example.toml) for a full reference of `[paths]`, `[defaults]`, `[cgroups]`, `[mobile]`, `[clipboard]`, `[hooks]`, `[actions.*]`, `[agents.*]`, `[repos.*]`, `[pools.*]`, `[slots.*]`, `[peers.*]`, and `[monitors.*]`.

### Copy / paste images over SSH (Kitty & tmux)

- **Inside `orchard tui` (direct over SSH, outside `tmux`):** pressing `Ctrl-V` in prompt inputs uses Kitty / Ghostty **OSC 5522** to pull PNG/JPEG screenshots (saved to `state/attachments/`) or text directly from your local clipboard over plain SSH.
- **Inside attached `tmux` agent sessions over SSH:** tmux does not forward OSC 5522 responses, so configure your local Linux desktop SSH alias in your machine-local `config.local.toml` (sibling to `config.toml`) or via `ORCHARD_CLIPBOARD_SSH_HOST`:

  ```toml
  [clipboard]
  remote_ssh_host = "linux"
  ```

  `orchard attach` automatically sets `@orchard_config`, `set-clipboard on`, `allow-passthrough on`, and binds `Ctrl-V` (inside `orchard-*` sessions outside `vim`/`nvim`/`vi`/`nano`/`less`) plus `Ctrl-b v` / `Ctrl-b Ctrl-v` to `orchard paste`. When `orch` is also installed on the same machine, the bindings automatically dispatch `orchard-*` sessions to `orchard` and `orch-*` sessions to `orch` without clobbering each other.
  You can test remote clipboard resolution directly with `orchard paste --remote-only`.

## Development

```bash
uv run pytest
uv run ruff check .
```

## License

MIT
