"""基于仓内模拟引擎的现行网页面板同源 + CSRF 扫码登录 API 集成测试。"""

import base64
from dataclasses import replace
import json
import sys
import time

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from helpers.bilibili_cases import write_fixture_engine_config
from helpers.login_sessions import DashboardLoginClient
from upload_platform.adapters.bilibili.config import EngineConfig
from upload_platform.api.app import create_app
from upload_platform.application.login_sessions import validate_png
from upload_platform.domain.core import uid
from upload_platform.infrastructure import database as db

BUILD = "core-protocol-v1-fixture"


@pytest.fixture
def dashboard_login(config, tmp_path, monkeypatch):
    gate = tmp_path / "qr-gate"
    engine_file, control = write_fixture_engine_config(
        tmp_path,
        executable=sys.executable,
        build_id=BUILD,
        state_dir_name="private-engine",
        capabilities_extra={
            "upload_ready": True,
            "verified_publish_modes": ["public"],
            "metadata_limits": {
                "title": 80,
                "part_title": 80,
                "description": 2000,
                "tag": 20,
                "tag_count": 10,
                "part_count": 100,
            },
        },
        control_payload={"qr_gate": str(gate)},
    )
    monkeypatch.setenv("BUE_FIXTURE_CONTROL", str(control))
    cfg = replace(config, bilibili=EngineConfig.load(engine_file))
    app = create_app(cfg)
    origin = cfg.api_url.rstrip("/")
    with TestClient(app, base_url=origin) as raw:
        yield DashboardLoginClient(raw, origin), app, cfg, gate


def test_dashboard_csrf_login_qr_cancel_and_resume(dashboard_login):
    dash, app, cfg, gate = dashboard_login

    # 1. 同源 + CSRF 创建扫码会话、验证幂等重放、拉取 no-store 二维码 PNG 并取消。
    create_key = uid()
    created = dash.post_session(body={"platform": "bilibili"}, key=create_key)
    assert created.status_code == 202, created.text
    first_id = created.json()["session_id"]
    replay = dash.post_session(body={"platform": "bilibili"}, key=create_key)
    assert replay.status_code == 202 and replay.json()["session_id"] == first_id

    ready = dash.wait_session(first_id, lambda x: x["challenge"] is not None, timeout=15)
    qr = dash.get(ready["challenge"]["image_path"])
    assert qr.status_code == 200 and qr.headers["content-type"] == "image/png"
    assert qr.headers["cache-control"] == "no-store"
    assert qr.headers["x-content-type-options"] == "nosniff"
    assert validate_png(base64.b64encode(qr.content)) == qr.content

    cancelled = dash.post_session(f"/{first_id}/cancel")
    assert cancelled.status_code == 202, cancelled.text
    done_cancel = dash.wait_session(first_id, lambda x: x["outcome"] is not None, timeout=15)
    assert done_cancel["outcome"] == "cancelled"
    assert dash.get(ready["challenge"]["image_path"]).status_code == 410

    # 2. 在 finalizing 阶段注入提交回滚，随后通过面板 CSRF /resume 恢复成功。
    failed_once = []

    def fault(point):
        if point == "before_commit" and not failed_once:
            with app.state.database.read() as conn:
                rows = db.many(conn, select(db.account_maintenance))
            if any(
                r["execution"].get("login_session", {}).get("phase") == "finalizing" for r in rows
            ):
                failed_once.append(True)
                raise RuntimeError("injected commit rollback")

    app.state.service.fault = fault
    second_id = dash.create_session(platform="bilibili")
    second_ready = dash.wait_session(second_id, lambda x: x["challenge"] is not None, timeout=15)
    gate.touch()
    recovering = dash.wait_session(second_id, lambda x: x["phase"] == "recovering", timeout=15)
    assert recovering["outcome"] is None and failed_once

    sessions = app.state.login_sessions
    until = time.monotonic() + 5
    while second_id in sessions.threads and time.monotonic() < until:
        time.sleep(0.02)

    resumed = dash.post_session(f"/{second_id}/resume")
    assert resumed.status_code == 202, resumed.text
    succeeded = dash.wait_session(second_id, lambda x: x["outcome"] is not None, timeout=15)
    assert succeeded["outcome"] == "succeeded"
    assert succeeded["account_summary"]["remote_user_id"] == "42"
    assert succeeded["account_summary"]["availability"] == "ready"
    assert "credential_reference" not in json.dumps(succeeded)
    assert dash.get(second_ready["challenge"]["image_path"]).status_code == 410

    accounts = dash.get("/api/v1/accounts?view=summary")
    assert accounts.status_code == 200
    assert any(item["remote_user_id"] == "42" for item in accounts.json()["items"])
    assert "credential_reference" not in accounts.text

    # 验证二维码 PNG 字节从未落盘到 Core 数据目录（含 SQLite -wal）。
    for path in cfg.data_dir.rglob("*"):
        if path.is_file():
            assert qr.content not in path.read_bytes()


def test_dashboard_login_rejects_cross_site_and_missing_csrf(dashboard_login):
    dash, _, _, _ = dashboard_login
    body = {"platform": "bilibili"}

    missing_csrf = dash.post_session(body=body, headers=dash.read_headers)
    assert (missing_csrf.status_code, missing_csrf.json()["code"]) == (403, "forbidden_source")

    wrong_csrf = dash.post_session(
        body=body,
        headers={**dash.write_headers, "X-Upload-Platform-CSRF": "wrong"},
    )
    assert (wrong_csrf.status_code, wrong_csrf.json()["code"]) == (403, "forbidden_source")

    cross_site = dash.post_session(
        body=body,
        headers={
            **dash.write_headers,
            "Origin": "https://evil.example",
            "Sec-Fetch-Site": "cross-site",
        },
    )
    assert (cross_site.status_code, cross_site.json()["code"]) == (403, "forbidden_source")

    cross_read = dash.get(
        "/api/v1/account-login-sessions",
        headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
    )
    assert (cross_read.status_code, cross_read.json()["code"]) == (403, "forbidden_source")
