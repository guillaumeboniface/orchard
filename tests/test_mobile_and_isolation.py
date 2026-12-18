"""Tests for side-by-side Mobile PWA servers, context cookies, previews, and custom actions."""

from __future__ import annotations

import json
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from orchard.config import load_config
from orchard.contexts import create_context
from orchard.mobile import install_mobile_service, start_mobile_server_background
from orchard.previews import PreviewStore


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
    (path / "README.md").write_text("# demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)
    return path


def _http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, object] | None = None,
) -> tuple[int, dict[str, object]]:
    req_headers = dict(headers or {})
    data: bytes | None = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_two_mobile_servers_run_side_by_side_with_isolated_state_and_cookies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ORCHARD_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("ORCHARD_DATA_HOME", str(tmp_path / "data"))

    repo_a = _init_git_repo(tmp_path / "repo-work")
    repo_b = _init_git_repo(tmp_path / "repo-personal")

    cfg_a_path = create_context("work", repo_path=repo_a, base_ref="main")
    cfg_b_path = create_context("personal", repo_path=repo_b, base_ref="main")
    with cfg_b_path.open("a", encoding="utf-8") as fh:
        fh.write('\n[actions.greet]\nlabel = "Say Hi"\ncommand = "echo hi"\n')

    cfg_a = load_config(cfg_a_path)
    cfg_b = load_config(cfg_b_path)

    # Register a preview only in personal context
    demo_dir = tmp_path / "demo"
    demo_dir.mkdir()
    (demo_dir / "index.html").write_text("<h1>Personal Preview</h1>", encoding="utf-8")
    PreviewStore(cfg_b).register(demo_dir, name="my-demo")

    srv_a, _thread_a = start_mobile_server_background(
        cfg_a, host="127.0.0.1", port=0, include_remote=False, token="tok-work"
    )
    srv_b, _thread_b = start_mobile_server_background(
        cfg_b, host="127.0.0.1", port=0, include_remote=False, token="tok-pers"
    )
    try:
        assert srv_a.bind_port != srv_b.bind_port
        assert srv_a.preview_port != srv_b.preview_port
        assert cfg_a.mobile_cookie_name == "orchard_work_mobile_token"
        assert cfg_b.mobile_cookie_name == "orchard_personal_mobile_token"

        # State endpoints return distinct contexts and actions
        st_a, data_a = _http_json(
            f"http://127.0.0.1:{srv_a.bind_port}/api/state",
            headers={"Authorization": "Bearer tok-work"},
        )
        st_b, data_b = _http_json(
            f"http://127.0.0.1:{srv_b.bind_port}/api/state",
            headers={"Authorization": "Bearer tok-pers"},
        )
        assert st_a == 200 and data_a["context"] == "work"
        assert st_b == 200 and data_b["context"] == "personal"
        assert data_a["actions"] == []
        assert [a["name"] for a in data_b["actions"]] == ["greet"]

        # CSRF check blocks mutating POST without X-Orchard-Request header
        st_csrf, _ = _http_json(
            f"http://127.0.0.1:{srv_b.bind_port}/api/reap",
            method="POST",
            headers={"Authorization": "Bearer tok-pers"},
            body={},
        )
        assert st_csrf == 403

        # Preview server serves personal's preview and not work's
        pv_req = urllib.request.Request(
            f"http://127.0.0.1:{srv_b.preview_port}/preview/my-demo/",
            headers={"Authorization": "Bearer tok-pers"},
        )
        with urllib.request.urlopen(pv_req, timeout=5) as resp:
            assert resp.status == 200
            assert "Personal Preview" in resp.read().decode("utf-8")
    finally:
        for srv in (srv_a, srv_b):
            srv.hub.stop()
            srv.shutdown()
            srv.server_close()


def test_mobile_service_installers_are_context_namespaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ORCHARD_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("ORCHARD_DATA_HOME", str(tmp_path / "data"))
    cfg = load_config(create_context("personal"))

    svc_path, msg_linux = install_mobile_service(cfg, enable=False, platform="linux")
    assert svc_path.name == "orchard-personal-mobile.service"
    assert "ORCHARD_CONTEXT=personal" in svc_path.read_text(encoding="utf-8")
    assert "orchard-personal-mobile.service" in msg_linux

    plist_path, msg_mac = install_mobile_service(cfg, enable=False, platform="darwin")
    assert plist_path.name == "dev.orchard.personal.mobile.plist"
    assert "dev.orchard.personal.mobile" in plist_path.read_text(encoding="utf-8")
    assert "dev.orchard.personal.mobile.plist" in msg_mac
