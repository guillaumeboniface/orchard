"""Tests for context-isolated monitors, script checks, and systemd/launchd timer generation."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from orchard.config import load_config
from orchard.contexts import create_context
from orchard.monitors import (
    MonitorStore,
    extract_workflow_failure_signature,
    install_launchd_timer,
    install_systemd_timer,
    monitor_tmux_session_name,
    run_monitor_once,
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


def test_monitor_namespace_and_script_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ORCHARD_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("ORCHARD_DATA_HOME", str(tmp_path / "data"))
    repo = _init_git_repo(tmp_path / "repo")
    cfg_path = create_context("pers", repo_path=repo, base_ref="main")
    with cfg_path.open("a", encoding="utf-8") as fh:
        fh.write(
            "\n[monitors.health]\n"
            'schedule = "5m"\n'
            'kind = "script"\n'
            'action = "alert"\n'
            'mode = "observe"\n'
            'repo = "repo"\n'
            "command = 'echo "
            '"{\\"status\\": \\"alert\\", \\"summary\\": \\"ctx=$ORCHARD_CONTEXT\\"}"\'\n'
        )
    cfg = load_config(cfg_path)
    assert monitor_tmux_session_name(cfg, "health") == "orchard-pers-mon-health"

    st = run_monitor_once(cfg, cfg.monitors["health"])
    assert st.status == "alert"
    assert "ctx=pers" in st.last_summary
    assert MonitorStore(cfg).get("health").status == "alert"


def test_timer_installers_are_context_namespaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ORCHARD_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("ORCHARD_DATA_HOME", str(tmp_path / "data"))
    cfg_path = create_context("sideproj")
    cfg = load_config(cfg_path)

    svc, tmr, msg_sys = install_systemd_timer(cfg, enable=False)
    assert "orchard-sideproj-tick.timer" in msg_sys
    assert svc.is_file() and tmr.is_file()
    svc_text = svc.read_text(encoding="utf-8")
    assert "ORCHARD_CONTEXT=sideproj" in svc_text
    assert f"ORCHARD_CONFIG={cfg.config_path}" in svc_text

    plist, msg_mac = install_launchd_timer(cfg, enable=False)
    assert "dev.orchard.sideproj.tick.plist" in msg_mac
    assert plist.is_file()
    plist_text = plist.read_text(encoding="utf-8")
    assert "dev.orchard.sideproj.tick" in plist_text
    assert "ORCHARD_CONTEXT" in plist_text


def test_workflow_failure_signature_extraction() -> None:
    log = (
        "Step 1: ok\n"
        "##[error]Process completed with exit code 1.\n"
        "FAILED tests/test_auth.py::test_refresh - AssertionError: expired\n"
    )
    kind, dedup_key = extract_workflow_failure_signature(log)
    assert kind
    assert dedup_key.startswith("workflow:")
