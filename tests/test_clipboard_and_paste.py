"""Tests for SSH clipboard paste, config resolution, and tmux binding coexistence."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from orchard.agents import _build_tmux_paste_bind_commands
from orchard.cli import main
from orchard.config import ClipboardConfig, load_config
from orchard.contexts import create_context, resolve_config_path
from orchard.notify import (
    ClipboardContent,
    _remote_clipboard_display_env_snippet,
    paste_clipboard_content,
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
    (path / "app.py").write_text("print('hello')\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)
    return path


def test_resolve_config_path_ignores_empty_string(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ORCHARD_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("ORCHARD_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("ORCHARD_CONTEXT", raising=False)
    monkeypatch.delenv("ORCHARD_CONFIG", raising=False)

    repo = _init_git_repo(tmp_path / "repo")
    expected_cfg = create_context("personal", repo_path=repo, base_ref="main")

    # Empty string from an unset tmux @orchard_config option must fall back cleanly.
    resolved, ctx = resolve_config_path(config_path="")
    assert resolved == expected_cfg
    assert ctx == "personal"

    resolved_ws, ctx_ws = resolve_config_path(config_path="   ")
    assert resolved_ws == expected_cfg
    assert ctx_ws == "personal"


def test_clipboard_config_and_env_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ORCHARD_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("ORCHARD_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("ORCHARD_CLIPBOARD_SSH_HOST", raising=False)

    repo = _init_git_repo(tmp_path / "repo")
    cfg_path = create_context("clipctx", repo_path=repo, base_ref="main")

    cfg = load_config(cfg_path)
    assert cfg.clipboard == ClipboardConfig(remote_ssh_host="", display="")
    assert cfg.clipboard.effective_remote_ssh_host == ""

    # Env var fallback when config.clipboard.remote_ssh_host is unset.
    monkeypatch.setenv("ORCHARD_CLIPBOARD_SSH_HOST", "linux-env")
    assert cfg.clipboard.effective_remote_ssh_host == "linux-env"

    # Machine-local config.local.toml overrides env fallback and sets display.
    local_cfg = cfg_path.parent / "config.local.toml"
    local_cfg.write_text(
        '[clipboard]\nremote_ssh_host = "linux"\ndisplay = ":1"\n',
        encoding="utf-8",
    )
    reloaded = load_config(cfg_path)
    assert reloaded.clipboard.remote_ssh_host == "linux"
    assert reloaded.clipboard.display == ":1"
    assert reloaded.clipboard.effective_remote_ssh_host == "linux"


def test_remote_clipboard_display_env_snippet_discovers_x11_and_wayland() -> None:
    snippet = _remote_clipboard_display_env_snippet()
    assert "systemctl --user show-environment" in snippet
    assert "WAYLAND_DISPLAY" in snippet
    assert "XAUTHORITY" in snippet
    assert "/tmp/.X11-unix/X*" in snippet

    x11_override = _remote_clipboard_display_env_snippet(":2")
    assert "export DISPLAY=:2;" in x11_override

    wl_override = _remote_clipboard_display_env_snippet("wayland-1")
    assert "export WAYLAND_DISPLAY=wayland-1;" in wl_override


def test_paste_clipboard_content_and_cli_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ORCHARD_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("ORCHARD_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("ORCHARD_CLIPBOARD_SSH_HOST", "linux")

    repo = _init_git_repo(tmp_path / "repo")
    cfg_path = create_context("pastectx", repo_path=repo, base_ref="main")
    cfg = load_config(cfg_path)

    png_bytes = b"\x89PNG\r\n\x1a\nfake-png-payload"
    monkeypatch.setattr(
        "orchard.notify._read_clipboard_remote_linux",
        lambda _cfg, *, want_image: ClipboardContent(image_bytes=png_bytes, image_ext="png"),
    )

    pasted = paste_clipboard_content(cfg, prefix="shot", remote_only=True)
    saved_path = Path(pasted.strip())
    assert saved_path.is_file()
    assert saved_path.parent == cfg.paths.attachments_dir
    assert saved_path.read_bytes() == png_bytes

    # CLI `orchard --config "" paste --remote-only` without --tmux-pane prints the saved path.
    rc = main(["--config", "", "paste", "--remote-only", "--prefix", "cli"])
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert Path(out).is_file()
    assert Path(out).read_bytes() == png_bytes


def test_tmux_paste_bindings_coexist_with_orch() -> None:
    solo = _build_tmux_paste_bind_commands(orchard_bin="/usr/local/bin/orchard", orch_bin=None)
    assert ("prefix", "v") in solo
    assert ("prefix", "C-v") in solo
    assert ("root", "C-v") in solo
    assert "orchard-*" in " ".join(solo[("root", "C-v")])
    assert "orch-*" not in " ".join(solo[("root", "C-v")])

    both = _build_tmux_paste_bind_commands(
        orchard_bin="/usr/local/bin/orchard",
        orch_bin="/usr/local/bin/orch",
    )
    assert "orch-*" in " ".join(both[("prefix", "v")])
    assert "orchard" in " ".join(both[("prefix", "v")])
    assert "orchard-*" in " ".join(both[("root", "C-v")])
    assert "orch-*" in " ".join(both[("root", "C-v")])

    if not shutil.which("tmux"):
        pytest.skip("tmux not installed")

    # Verify the generated bind-key commands parse cleanly in a real isolated tmux server.
    sock = f"orchard-bind-test-{os.getpid()}"
    try:
        start = subprocess.run(
            ["tmux", "-L", sock, "-f", "/dev/null", "new-session", "-d", "-s", "orchard-test"],
            text=True,
            capture_output=True,
            check=False,
        )
        if start.returncode != 0:
            pytest.skip(f"Cannot start isolated tmux server: {start.stderr.strip()}")
        for cmd in both.values():
            isolated_cmd = ["tmux", "-L", sock, *cmd[1:]]
            proc = subprocess.run(isolated_cmd, text=True, capture_output=True, check=False)
            assert proc.returncode == 0, f"tmux rejected {isolated_cmd}: {proc.stderr}"

        listed = subprocess.run(
            ["tmux", "-L", sock, "list-keys", "-T", "root", "C-v"],
            text=True,
            capture_output=True,
            check=True,
        ).stdout
        assert "orchard-*" in listed
        assert "orch-*" in listed
    finally:
        subprocess.run(
            ["tmux", "-L", sock, "kill-server"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
