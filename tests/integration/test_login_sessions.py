"""连接真实 Rust 测试构建与本地 HTTP 模拟服务的跨仓扫码登录集成测试（主路径为面板同源 + CSRF，另留旧桥接兼容契约）。"""

import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import time

import pytest
from sqlalchemy import select, update

from conftest import save_manifest
from helpers.login_sessions import BUE_REAL_ENGINE_SKIP, open_real_rust_login_env
from upload_platform.application.contracts import Registration, Submission
from upload_platform.application.login_sessions import validate_png
from upload_platform.domain.core import uid
from upload_platform.execution.leases import ExecutionStore
from upload_platform.infrastructure import database as db

pytestmark = BUE_REAL_ENGINE_SKIP


@pytest.fixture
def dashboard_rust(config, tmp_path, monkeypatch):
    with open_real_rust_login_env(config, tmp_path, monkeypatch) as env:
        yield env


def test_dashboard_scan_without_worker_idempotency_safe_png_and_summary(dashboard_rust):
    dash, server, app, config = dashboard_rust
    server[1]["qr_pending"] = True
    assert dash.get("/api/v1/system/health").json()["workers"] == []
    assert dash.get("/api/v1/system/capabilities").json()["gui_login"]["available"]

    # 现行网页面板主路径须拦截缺 CSRF 的写请求与跨站来源读取。
    missing_csrf = dash.post_session(headers=dash.read_headers)
    assert (missing_csrf.status_code, missing_csrf.json()["code"]) == (403, "forbidden_source")
    cross_site = dash.get(
        "/api/v1/account-login-sessions",
        headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
    )
    assert (cross_site.status_code, cross_site.json()["code"]) == (403, "forbidden_source")

    key = uid()
    first = dash.post_session(key=key)
    assert first.status_code == 202, first.text
    identifier = first.json()["session_id"]
    assert dash.post_session(key=key).json()["session_id"] == identifier
    assert dash.post_session().status_code == 409

    value = dash.wait_session(identifier, lambda x: x["challenge"] is not None)
    image_path = value["challenge"]["image_path"]
    image = dash.get(image_path)
    assert image.status_code == 200 and image.headers["content-type"] == "image/png"
    assert image.headers["cache-control"] == "no-store"
    assert image.headers["x-content-type-options"] == "nosniff"
    assert validate_png(base64.b64encode(image.content)) == image.content
    assert server[2] not in json.dumps(value)
    assert not any(
        k in json.dumps(value)
        for k in ("credential_reference", "state_root", "engine_request", "png_base64")
    )
    for path in config.data_dir.rglob("*"):
        if path.is_file():
            raw = path.read_bytes()
            assert b"png_base64" not in raw and b"synthetic-qr" not in raw
            assert image.content not in raw

    assert dash.get("/api/v1/account-login-sessions").json()["items"][0]["session_id"] == identifier
    for suffix in ("start", "complete", "identified"):
        blocked = dash.raw.post(
            f"/api/v1/account-maintenance/{identifier}/{suffix}",
            json={},
            headers={"X-Upload-Platform-Client": "cli-v1", "Idempotency-Key": uid()},
        )
        assert blocked.status_code == 409

    server[1]["qr_pending"] = False
    done = dash.wait_session(identifier, lambda x: x["outcome"] is not None)
    assert done["outcome"] == "succeeded", done
    assert done["account_summary"]["remote_user_id"] == "42"
    assert dash.get(image_path).status_code == 410
    assert dash.get("/api/v1/account-login-sessions").json() == {"items": []}

    summary = dash.get("/api/v1/accounts?view=summary").json()
    assert "credential_reference" not in json.dumps(summary)
    assert len([x for x in server[1]["calls"] if "auth_code" in x]) == 1
    assert app.state.login_sessions.accounts.get(identifier)["execution"]["exit_confirmed"]


def test_cancel_and_explicit_new_challenge(dashboard_rust):
    dash, server, _, _ = dashboard_rust
    server[1]["qr_pending"] = True
    identifier = dash.create_session()
    value = dash.wait_session(identifier, lambda x: x["challenge"] is not None)
    key = uid()
    assert dash.post_session(f"/{identifier}/cancel", key=key).status_code in (200, 202)
    assert dash.post_session(f"/{identifier}/cancel", key=key).status_code in (200, 202)
    done = dash.wait_session(identifier, lambda x: x["outcome"] is not None)
    assert done["outcome"] == "cancelled"
    assert dash.get(value["challenge"]["image_path"]).status_code == 410

    server[1]["qr_pending"] = False
    another = dash.create_session()
    assert another != identifier
    assert dash.wait_session(another, lambda x: x["outcome"] is not None)["outcome"] == "succeeded"


def test_relogin_same_mid_preserves_disabled_and_old_reference_on_failure(dashboard_rust):
    dash, server, app, _ = dashboard_rust
    identifier = dash.create_session()
    done = dash.wait_session(identifier, lambda x: x["outcome"] is not None)
    account_id = done["account_id"]
    with app.state.database.transaction() as conn:
        account = db.get(conn, db.accounts, account_id)
        conn.execute(
            update(db.accounts).where(db.accounts.c.id == account_id).values(enabled=False)
        )

    server[1]["qr_poll_code"] = -999
    failed = dash.create_session(account_id=account_id)
    failure = dash.wait_session(failed, lambda x: x["outcome"] is not None)
    assert failure["outcome"] == "failed"
    assert failure["error"]["code"] == "LOGIN_PLATFORM_ERROR"
    with app.state.database.read() as conn:
        assert (
            db.get(conn, db.accounts, account_id)["credential_reference"]
            == account["credential_reference"]
        )
        assert db.many(conn, select(db.account_blocks)) == []

    server[1]["qr_poll_code"] = None
    # 重新扫入相同 MID，应走服务端归属识别握手并保留既有停用状态。
    again = dash.create_session()
    result = dash.wait_session(again, lambda x: x["outcome"] is not None)
    assert result["outcome"] == "succeeded" and result["account_id"] == account_id
    assert result["account_summary"]["availability"] == "disabled"
    with app.state.database.read() as conn:
        assert (
            len(db.many(conn, select(db.accounts).where(db.accounts.c.platform == "bilibili"))) == 1
        )


def test_core_commit_failure_resumes_existing_published_version(dashboard_rust):
    dash, server, app, config = dashboard_rust
    sessions = app.state.login_sessions
    failed = []

    def fault(point):
        if point == "before_commit" and not failed:
            with app.state.database.read() as conn:
                rows = db.many(conn, select(db.account_maintenance))
            if any(
                r["execution"].get("login_session", {}).get("phase") == "finalizing" for r in rows
            ):
                failed.append(True)
                raise RuntimeError("injected commit rollback")

    app.state.service.fault = fault
    identifier = dash.create_session()
    value = dash.wait_session(identifier, lambda x: x["phase"] == "recovering")
    assert value["outcome"] is None and failed
    with app.state.database.read() as conn:
        assert not db.many(conn, select(db.accounts).where(db.accounts.c.platform == "bilibili"))
    versions = list((config.bilibili.state_root / "credentials").glob("*.json"))
    assert len(versions) == 1

    # 等待旧协调线程释放所有权后再显式调用面板 CSRF /resume。
    until = time.monotonic() + 5
    while identifier in sessions.threads and time.monotonic() < until:
        time.sleep(0.02)
    assert dash.post_session(f"/{identifier}/resume").status_code == 202
    assert (
        dash.wait_session(identifier, lambda x: x["outcome"] is not None)["outcome"] == "succeeded"
    )
    assert list((config.bilibili.state_root / "credentials").glob("*.json")) == versions
    assert len([x for x in server[1]["calls"] if "auth_code" in x]) == 1


@pytest.mark.parametrize("corruption", ["identity", "extra_field", "png", "oversized"])
def test_malformed_machine_messages_do_not_escape_into_storage(
    dashboard_rust, monkeypatch, corruption
):
    dash, server, app, config = dashboard_rust
    server[1]["qr_pending"] = True
    sessions = app.state.login_sessions
    original = sessions._consume
    marker = "SENSITIVE-INJECTED-PROTOCOL-CONTENT"
    wrong_id = uid()
    seen_errors = []

    def corrupt(identifier, generation, line, host, last_seq):
        value = json.loads(line)
        if value.get("type") == "login_qr_ready":
            if corruption == "identity":
                value["operation_id"] = wrong_id
            elif corruption == "extra_field":
                value["cookie"] = marker
            elif corruption == "png":
                value["png_base64"] = base64.b64encode(marker.encode()).decode()
            else:
                value["png_base64"] = marker + ("A" * 180000)
            line = json.dumps(value)
        try:
            return original(identifier, generation, line, host, last_seq)
        except Exception as exc:
            seen_errors.append(str(exc))
            raise

    monkeypatch.setattr(sessions, "_consume", corrupt)
    identifier = dash.create_session()
    result = dash.wait_session(identifier, lambda x: x["outcome"] is not None)
    assert result["outcome"] == "failed" and result["challenge"] is None
    assert result["error"]["code"] == "login_interrupted"
    if corruption == "identity":
        assert any("wrong identity" in msg for msg in seen_errors)
    needle = (wrong_id if corruption == "identity" else marker).encode()
    for path in config.data_dir.rglob("*"):
        if path.is_file():
            content = path.read_bytes()
            assert needle not in content
            if corruption == "oversized":
                assert (b"A" * 1000) not in content


@pytest.mark.parametrize("known", [True, False], ids=["relogin", "add-same-mid"])
def test_cancel_while_waiting_for_upload_keeps_credentials_and_lease(
    dashboard_rust, work_factory, known
):
    dash, server, app, _ = dashboard_rust
    initial = dash.create_session()
    account = dash.wait_session(initial, lambda x: x["outcome"] is not None)["account_id"]

    directory, manifest = work_factory()
    manifest["work"].pop("cover", None)
    for video in manifest["assets"]["videos"]:
        video.pop("subtitles", None)
    manifest["upload_units"][0]["targets"] = [
        {
            "platform": "bilibili",
            "account": "bilibili:42",
            "options": {"category_id": 171, "copyright": 1, "publish_mode": "public"},
        }
    ]
    save_manifest(directory, manifest)
    app.state.service.registration(uid(), Registration(directory=str(directory), manifest=manifest))
    app.state.service.submit(manifest["work"]["id"], uid(), Submission())

    store = ExecutionStore(app.state.database)
    store.config = replace(store.config, lease_seconds=60)
    store.register()
    attempt = store.claim()
    assert attempt
    with app.state.database.read() as conn:
        before = db.get(conn, db.accounts, account)

    identifier = dash.create_session(account_id=account if known else None)
    phase = "waiting_for_executions" if known else "waiting_for_account"
    value = dash.wait_session(
        identifier, lambda x: x["phase"] == phase and x["account_id"] == account
    )
    assert value["challenge"] is None
    conflict = dash.raw.post(
        "/api/v1/account-maintenance",
        json={"kind": "renew", "account_id": account},
        headers={"X-Upload-Platform-Client": "cli-v1", "Idempotency-Key": uid()},
    )
    assert conflict.status_code == 409
    assert dash.post_session(f"/{identifier}/cancel").status_code == 202
    done = dash.wait_session(identifier, lambda x: x["outcome"] is not None)
    assert done["outcome"] == "cancelled"
    assert len([x for x in server[1]["calls"] if "auth_code" in x]) == (1 if known else 2)
    with app.state.database.read() as conn:
        assert db.get(conn, db.accounts, account) == before
        assert (
            db.one(conn, select(db.leases).where(db.leases.c.attempt_id == attempt["id"]))[
                "released_at"
            ]
            is None
        )
        assert not db.many(conn, select(db.account_blocks))
    store.finish(attempt, "permanent", proof="no_execution_intent")


@pytest.mark.parametrize("same_key", [True, False])
def test_concurrent_creation_never_spawns_duplicate_login(dashboard_rust, same_key):
    dash, server, _, _ = dashboard_rust
    server[1]["qr_pending"] = True
    key = uid()
    with ThreadPoolExecutor(max_workers=4) as pool:
        replies = list(
            pool.map(lambda _: dash.post_session(key=key if same_key else uid()), range(4))
        )
    accepted = [r for r in replies if r.status_code == 202]
    assert len(accepted) == (4 if same_key else 1)
    assert all(r.status_code in (202, 409) for r in replies)
    identifiers = {r.json()["session_id"] for r in accepted}
    assert len(identifiers) == 1
    identifier = identifiers.pop()
    dash.wait_session(identifier, lambda x: x["challenge"] is not None)
    assert len([x for x in server[1]["calls"] if "auth_code" in x]) == 1
    dash.post_session(f"/{identifier}/cancel")
    assert (
        dash.wait_session(identifier, lambda x: x["outcome"] is not None)["outcome"] == "cancelled"
    )
    if same_key:
        replay = dash.post_session(key=key)
        assert replay.json()["session_id"] == identifier
        assert replay.json()["outcome"] == "cancelled"


def test_gui_bridge_v1_compat_contract(dashboard_rust):
    """保留旧 gui-bridge-v1 兼容契约：可扫码、仅放行白名单只读、拒绝全量账号与混带浏览器头。"""
    dash, server, _, _ = dashboard_rust
    raw = dash.raw
    bridge_headers = {"X-Upload-Platform-Client": "gui-bridge-v1"}

    # 1. 白名单只读放行，非白名单全量账号列表拒绝，混带浏览器同源头拒绝。
    assert raw.get("/api/v1/system/health", headers=bridge_headers).status_code == 200
    assert raw.get("/api/v1/system/capabilities", headers=bridge_headers).status_code == 200
    assert raw.get("/api/v1/accounts?view=summary", headers=bridge_headers).status_code == 200

    blocked_accounts = raw.get("/api/v1/accounts", headers=bridge_headers)
    assert (blocked_accounts.status_code, blocked_accounts.json()["code"]) == (
        403,
        "forbidden_source",
    )
    mixed_browser = raw.post(
        "/api/v1/account-login-sessions",
        json={},
        headers={**bridge_headers, **dash.write_headers, "Idempotency-Key": uid()},
    )
    assert (mixed_browser.status_code, mixed_browser.json()["code"]) == (403, "forbidden_source")

    # 2. 旧桥接仍可走真实 Rust 引擎完成一次扫码与拉取 no-store 二维码。
    server[1]["qr_pending"] = True
    created = dash.post_session(headers=bridge_headers)
    assert created.status_code == 202, created.text
    identifier = created.json()["session_id"]

    ready = dash.wait_session(
        identifier, lambda x: x["challenge"] is not None, headers=bridge_headers
    )
    qr = dash.get(ready["challenge"]["image_path"], headers=bridge_headers)
    assert qr.status_code == 200 and qr.headers["content-type"] == "image/png"
    assert qr.headers["cache-control"] == "no-store"

    server[1]["qr_pending"] = False
    done = dash.wait_session(identifier, lambda x: x["outcome"] is not None, headers=bridge_headers)
    assert done["outcome"] == "succeeded", done
    assert done["account_summary"]["remote_user_id"] == "42"
    summary = dash.get("/api/v1/accounts?view=summary", headers=bridge_headers)
    assert summary.status_code == 200 and "credential_reference" not in summary.text
