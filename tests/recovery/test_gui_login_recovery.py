"""跨仓扫码登录取消竞争、本地超时与真实 API 进程崩溃恢复测试（走现行面板同源 + CSRF 主路径）。"""

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

import httpx
import pytest
from sqlalchemy import select, update

from helpers.engine_isolation import isolate, lock_engine_image

from helpers.login_sessions import (
    BUE_REAL_ENGINE_SKIP,
    DashboardLoginClient,
    open_real_rust_login_env,
)
from upload_platform.config import Config
from upload_platform.domain.core import uid
from upload_platform.infrastructure import database as db
from upload_platform.infrastructure.database import Database
from upload_platform.infrastructure.windows import stop_verified

pytestmark = BUE_REAL_ENGINE_SKIP


@pytest.fixture
def dashboard_rust(config, tmp_path, monkeypatch):
    with open_real_rust_login_env(config, tmp_path, monkeypatch) as env:
        yield env


def test_unstarted_cancel_wins_and_missing_identity_stays_recovering(dashboard_rust, monkeypatch):
    dash, _, app, _ = dashboard_rust
    sessions = app.state.login_sessions
    kick = sessions.kick
    monkeypatch.setattr(sessions, "kick", lambda _: None)
    identifier = dash.create_session()
    assert dash.post_session(f"/{identifier}/cancel").status_code == 202
    monkeypatch.setattr(sessions, "kick", kick)
    kick(identifier)
    assert (
        dash.wait_session(identifier, lambda x: x["outcome"] is not None)["outcome"] == "cancelled"
    )
    assert "pid" not in sessions.accounts.get(identifier)["execution"]

    monkeypatch.setattr(sessions, "kick", lambda _: None)
    unknown = dash.create_session()
    sessions.accounts.start(unknown, uid())
    with app.state.database.transaction() as conn:
        current = db.get(conn, db.account_maintenance, unknown)
        meta = {**current["execution"]["login_session"], "owner_active": False}
        conn.execute(
            update(db.account_maintenance)
            .where(db.account_maintenance.c.id == unknown)
            .values(execution={**current["execution"], "login_session": meta})
        )
    monkeypatch.setattr(sessions, "kick", kick)
    kick(unknown)
    value = dash.wait_session(unknown, lambda x: x["phase"] == "recovering")
    assert value["outcome"] is None and not value["can_retry"]
    assert dash.post_session().status_code == 409


@pytest.mark.parametrize("mode", ["new", "cancel", "relogin"])
def test_locked_after_login_start_intent(dashboard_rust, tmp_path, monkeypatch, mode):
    from upload_platform.application import login_sessions

    dash, _, app, _ = dashboard_rust
    sessions = app.state.login_sessions
    database = sessions.database
    body = {}
    if mode == "relogin":
        initial = dash.create_session()
        account = dash.wait_session(initial, lambda x: x["outcome"] is not None)["account_id"]
        body = {"account_id": account}
        with database.read() as conn:
            old = db.get(conn, db.accounts, account)["credential_reference"]
    isolation, image = isolate(database, tmp_path, "bilibili")
    host = login_sessions.JobHost

    def reject(execution, *args, **kwargs):
        identifier = execution["job_name"].split("Maintenance-")[1]
        assert sessions.accounts.get(identifier)["status"] == "STARTING"
        if mode == "cancel":
            assert dash.post_session(f"/{identifier}/cancel").status_code == 202
        with lock_engine_image(image):
            return host(execution, *args, **kwargs)

    monkeypatch.setattr(login_sessions, "JobHost", reject)
    key = uid()
    identifier = dash.post_session(body=body, key=key).json()["session_id"]
    result = dash.wait_session(identifier, lambda x: x["outcome"] is not None)
    assert result["outcome"] == ("cancelled" if mode == "cancel" else "failed")
    saved = sessions.accounts.get(identifier)
    execution = saved["execution"]
    assert execution["never_started"] and execution["exit_confirmed"]
    assert execution["exit_proof"] == "create_process_rejected" and not execution.get("pid")
    assert not saved["credential_reference"] and isolation.paused() == ("bilibili",)
    assert dash.post_session(body=body, key=key).json()["session_id"] == identifier
    assert dash.post_session(body=body).status_code == 409
    if mode == "relogin":
        with database.read() as conn:
            assert db.get(conn, db.accounts, account)["credential_reference"] == old
            assert db.many(conn, select(db.account_blocks))
        sessions.service.clock = lambda: execution["retry_at"] + 1
        sessions.accounts.run_automatic_once()
        isolation.probe("bilibili", startup=True)
        sessions.accounts.run_automatic_once()
        with database.read() as conn:
            assert not db.many(conn, select(db.account_blocks))
            assert db.get(conn, db.accounts, account)["credential_reference"] == old
            assert sorted(conn.scalars(select(db.account_maintenance.c.kind))) == [
                "login",
                "login",
                "validate",
            ]


def test_automatic_launch_waits_and_rechecks_only_the_same_reference(
    dashboard_rust, tmp_path, clock
):
    dash, _, app, _ = dashboard_rust
    sessions = app.state.login_sessions
    accounts, database = sessions.accounts, sessions.database
    initial = dash.create_session()
    account = dash.wait_session(initial, lambda x: x["outcome"] is not None)["account_id"]
    isolation, image = isolate(database, tmp_path, "bilibili")
    sessions.service.clock = clock
    accounts.startup_validate()
    with lock_engine_image(image):
        accounts.run_automatic_once()
        assert isolation.paused() == ("bilibili",)
        with database.read() as conn:
            prior = db.one(
                conn,
                select(db.account_maintenance).where(db.account_maintenance.c.kind == "validate"),
            )
            assert prior["status"] == "FAILED" and prior["error"] == "engine_unavailable"
            clock.value = prior["execution"]["retry_at"]
        accounts.run_automatic_once()
        with database.read() as conn:
            assert len(db.many(conn, select(db.account_maintenance))) == 2
    isolation.probe("bilibili", startup=True)
    # A newer successful login supersedes the delayed read-only check.
    newer = dash.create_session(account_id=account)
    assert dash.wait_session(newer, lambda x: x["outcome"] is not None)["outcome"] == "succeeded"
    accounts.run_automatic_once()
    with database.read() as conn:
        assert (
            db.get(conn, db.accounts, account)["credential_reference"]
            != prior["old_credential_reference"]
        )
        assert len(db.many(conn, select(db.account_maintenance))) == 3
        assert not db.many(conn, select(db.account_blocks))


def test_cancel_racing_reliable_result_returns_success(dashboard_rust, monkeypatch):
    dash, _, app, _ = dashboard_rust
    sessions = app.state.login_sessions
    original = sessions._finish

    def raced(identifier, generation):
        # 模拟引擎已发布凭据并退出瞬间同时收到面板取消请求。
        assert dash.post_session(f"/{identifier}/cancel").status_code == 202
        return original(identifier, generation)

    monkeypatch.setattr(sessions, "_finish", raced)
    identifier = dash.create_session()
    assert (
        dash.wait_session(identifier, lambda x: x["outcome"] is not None)["outcome"] == "succeeded"
    )


def test_local_deadline_stops_pending_qr_and_releases_image(dashboard_rust):
    dash, server, app, _ = dashboard_rust
    server[1]["qr_pending"] = True
    identifier = dash.create_session()
    first = dash.wait_session(identifier, lambda x: x["challenge"] is not None)
    # 推进本地监督截止时间而非平台过期时间，核验强制终止并释放二维码。
    app.state.login_sessions._set(identifier, deadline_at=time.time() - 1)
    final = dash.wait_session(identifier, lambda x: x["outcome"] is not None)
    assert final["outcome"] == "expired" and final["error"]["code"] == "login_local_timeout"
    assert dash.get(first["challenge"]["image_path"]).status_code == 410


@pytest.mark.parametrize("point", ["qr", "before_commit", "after_commit"])
def test_actual_server_death_recovers_without_new_qr(dashboard_rust, tmp_path, point):
    _, server, _, base_config = dashboard_rust
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    data = tmp_path / "crash-core"
    config_file = tmp_path / "engine.json"
    engine = base_config.bilibili
    config_file.write_text(
        json.dumps(
            {
                "executable": str(engine.executable),
                "build_id": engine.build_id,
                "state_root": str(tmp_path / "crash-private"),
                "capabilities_file": str(engine.capabilities_file),
                "allow_test_engine": True,
            }
        ),
        encoding="utf-8",
    )
    origin = f"http://127.0.0.1:{port}"
    runtime_cfg = tmp_path / "gui-runtime.json"
    runtime_cfg.write_text(
        json.dumps(
            {
                "data_dir": str(data),
                "api_url": origin,
                "bilibili_config": str(config_file),
            }
        ),
        encoding="utf-8",
    )
    env = {
        **{k: v for k, v in os.environ.items() if not k.upper().startswith("UPLOAD_PLATFORM_")},
        "GUI_TEST_PORT": str(port),
        "BUE_PROTOCOL_FIXTURE": server[0],
        "GUI_TEST_MARKER": str(tmp_path / "crash-marker"),
        "PYTHONUTF8": "1",
    }
    helper = Path(__file__).parents[1] / "helpers" / "gui_server.py"
    processes = []

    raw = httpx.Client(base_url=origin, trust_env=False, timeout=5)
    dash = DashboardLoginClient(raw, origin, auto_refresh=False)

    def launch(crash=None):
        stream = (tmp_path / f"server-{len(processes)}.log").open("wb")
        child_env = {k: v for k, v in env.items() if k != "GUI_TEST_CRASH"}
        if crash:
            child_env["GUI_TEST_CRASH"] = crash
        process = subprocess.Popen(
            [sys.executable, str(helper), str(runtime_cfg)],
            env=child_env,
            stdout=stream,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        processes.append((process, stream))
        until = time.monotonic() + 15
        while time.monotonic() < until:
            try:
                if raw.get("/api/v1/system/health").status_code == 200:
                    return process
            except httpx.TransportError:
                pass
            if process.poll() is not None:
                raise AssertionError("test server exited before ready")
            time.sleep(0.05)
        raise AssertionError("test server not ready")

    server[1]["qr_pending"] = point == "qr"
    try:
        process = launch(None if point == "qr" else point)
        old_token = dash.refresh_csrf()
        identifier = dash.create_session()
        if point == "qr":
            first = dash.wait_session(identifier, lambda x: x["challenge"] is not None)
            process.terminate()
        process.wait(timeout=20)
        if point != "qr":
            assert process.returncode == 83 and (tmp_path / "crash-marker").exists()

        launch()
        # 重启后内存 CSRF 令牌已轮换：旧令牌写请求须被 403 拒绝，刷新会话后可继续查回与恢复。
        stale_write = dash.post_session()
        assert (stale_write.status_code, stale_write.json()["code"]) == (403, "forbidden_source")
        new_token = dash.refresh_csrf()
        assert new_token != old_token

        if point == "qr":
            # 无外部句柄时 API 死亡会立刻销毁命名 Job 且缺少退出证据，重启恢复须保守停在 recovering。
            result = dash.wait_session(identifier, lambda x: x["phase"] == "recovering")
            assert result["outcome"] is None and not result["can_retry"], result
            assert result["error"]["code"] == "login_recovery_required"
            assert dash.get(first["challenge"]["image_path"]).status_code == 410
        else:
            result = dash.wait_session(identifier, lambda x: x["outcome"] is not None)
            assert result["outcome"] == "succeeded", result
            assert len(list((tmp_path / "crash-private" / "credentials").glob("*.json"))) == 1
        assert len([x for x in server[1]["calls"] if "auth_code" in x]) == 1
    finally:
        raw.close()
        for process, stream in processes:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)
            stream.close()
        # 仅清理本次测试已标识的子引擎进程，避免断言失败时遗留孤儿进程。
        if data.exists():
            database = Database(Config(data))
            with database.read() as conn:
                operations = db.many(conn, select(db.account_maintenance))
            for operation in operations:
                if operation["execution"].get("assigned"):
                    stop_verified(operation["execution"])
            database.close()
