"""API integration tests for the current Dashboard same-origin + CSRF QR login path."""

import base64
from dataclasses import replace
import json
from pathlib import Path
import sys
import time

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from upload_platform.adapters.bilibili.config import EngineConfig
from upload_platform.api.app import create_app
from upload_platform.application.login_sessions import validate_png
from upload_platform.domain.core import uid
from upload_platform.infrastructure import database as db


BUILD = "core-protocol-v1-fixture"


@pytest.fixture
def dashboard_login(config, tmp_path, monkeypatch):
    caps_file = tmp_path / "capabilities.json"
    caps_file.write_text(
        json.dumps(
            {
                "protocol_version": 1,
                "engine_build_id": BUILD,
                "submit_api": "web",
                "upload_ready": True,
                "verified_publish_modes": ["public"],
                "login_interaction": {
                    "version": 1,
                    "modes": ["terminal", "machine"],
                    "image_type": "image/png",
                },
                "metadata_limits": {
                    "title": 80,
                    "part_title": 80,
                    "description": 2000,
                    "tag": 20,
                    "tag_count": 10,
                    "part_count": 100,
                },
            }
        ),
        encoding="utf-8",
    )
    gate = tmp_path / "qr-gate"
    control = tmp_path / "control.json"
    control.write_text(json.dumps({"qr_gate": str(gate)}), encoding="utf-8")
    monkeypatch.setenv("BUE_FIXTURE_CONTROL", str(control))
    engine = EngineConfig(
        Path(sys.executable),
        BUILD,
        tmp_path / "private-engine",
        caps_file,
        True,
        (str(Path(__file__).parents[1] / "helpers/bilibili_fixture.py"),),
    )
    cfg = replace(config, bilibili=engine)
    app = create_app(cfg)
    origin = cfg.api_url.rstrip("/")
    read_headers = {"Origin": origin, "Sec-Fetch-Site": "same-origin"}
    with TestClient(app, base_url=origin) as client:
        session = client.get("/api/v1/dashboard/session", headers=read_headers)
        assert session.status_code == 200
        write_headers = {**read_headers, "X-Upload-Platform-CSRF": session.json()["csrf_token"]}

        class DashboardClient:
            def __init__(self):
                self.raw = client
                self.app = app
                self.config = cfg
                self.gate = gate
                self.read_headers = read_headers
                self.write_headers = write_headers

            def get(self, path, headers=None):
                return client.get(path, headers=self.read_headers if headers is None else headers)

            def post(self, path, body, key=None, headers=None):
                merged = dict(self.write_headers if headers is None else headers)
                merged.setdefault("Idempotency-Key", key or uid())
                return client.post(path, json=body, headers=merged)

            def wait(self, identifier, predicate, timeout=15):
                deadline = time.monotonic() + timeout
                last = None
                while time.monotonic() < deadline:
                    response = self.get(f"/api/v1/account-login-sessions/{identifier}")
                    assert response.status_code == 200, response.text
                    last = response.json()
                    if predicate(last):
                        return last
                    time.sleep(0.05)
                raise AssertionError(f"session did not reach state: {last}")

        yield DashboardClient()


def test_dashboard_csrf_login_qr_cancel_and_resume(dashboard_login):
    dash = dashboard_login

    # 1. Create via same-origin + CSRF, verify idempotent replay, fetch no-store PNG, and cancel.
    create_key = uid()
    created = dash.post("/api/v1/account-login-sessions", {"platform": "bilibili"}, key=create_key)
    assert created.status_code == 202, created.text
    first_id = created.json()["session_id"]
    replay = dash.post("/api/v1/account-login-sessions", {"platform": "bilibili"}, key=create_key)
    assert replay.status_code == 202 and replay.json()["session_id"] == first_id

    ready = dash.wait(first_id, lambda x: x["challenge"] is not None)
    qr = dash.get(ready["challenge"]["image_path"])
    assert qr.status_code == 200 and qr.headers["content-type"] == "image/png"
    assert qr.headers["cache-control"] == "no-store"
    assert qr.headers["x-content-type-options"] == "nosniff"
    assert validate_png(base64.b64encode(qr.content)) == qr.content

    cancelled = dash.post(f"/api/v1/account-login-sessions/{first_id}/cancel", {})
    assert cancelled.status_code == 202, cancelled.text
    done_cancel = dash.wait(first_id, lambda x: x["outcome"] is not None)
    assert done_cancel["outcome"] == "cancelled"
    assert dash.get(ready["challenge"]["image_path"]).status_code == 410

    # 2. Inject a commit failure during finalizing, then recover via Dashboard CSRF /resume.
    failed_once = []

    def fault(point):
        if point == "before_commit" and not failed_once:
            with dash.app.state.database.read() as conn:
                rows = db.many(conn, select(db.account_maintenance))
            if any(
                r["execution"].get("login_session", {}).get("phase") == "finalizing" for r in rows
            ):
                failed_once.append(True)
                raise RuntimeError("injected commit rollback")

    dash.app.state.service.fault = fault
    second = dash.post("/api/v1/account-login-sessions", {"platform": "bilibili"})
    assert second.status_code == 202, second.text
    second_id = second.json()["session_id"]
    second_ready = dash.wait(second_id, lambda x: x["challenge"] is not None)
    dash.gate.touch()
    recovering = dash.wait(second_id, lambda x: x["phase"] == "recovering")
    assert recovering["outcome"] is None and failed_once

    sessions = dash.app.state.login_sessions
    until = time.monotonic() + 5
    while second_id in sessions.threads and time.monotonic() < until:
        time.sleep(0.02)

    resumed = dash.post(f"/api/v1/account-login-sessions/{second_id}/resume", {})
    assert resumed.status_code == 202, resumed.text
    succeeded = dash.wait(second_id, lambda x: x["outcome"] is not None)
    assert succeeded["outcome"] == "succeeded"
    assert succeeded["account_summary"]["remote_user_id"] == "42"
    assert succeeded["account_summary"]["availability"] == "ready"
    assert "credential_reference" not in json.dumps(succeeded)
    assert dash.get(second_ready["challenge"]["image_path"]).status_code == 410

    accounts = dash.get("/api/v1/accounts?view=summary")
    assert accounts.status_code == 200
    assert any(item["remote_user_id"] == "42" for item in accounts.json()["items"])
    assert "credential_reference" not in accounts.text

    # Verify PNG bytes never leak into Core data_dir (including SQLite -wal).
    for path in dash.config.data_dir.rglob("*"):
        if path.is_file():
            assert qr.content not in path.read_bytes()


def test_dashboard_login_rejects_cross_site_and_missing_csrf(dashboard_login):
    dash = dashboard_login
    body = {"platform": "bilibili"}

    missing_csrf = dash.post("/api/v1/account-login-sessions", body, headers=dash.read_headers)
    assert (missing_csrf.status_code, missing_csrf.json()["code"]) == (403, "forbidden_source")

    wrong_csrf = dash.post(
        "/api/v1/account-login-sessions",
        body,
        headers={**dash.write_headers, "X-Upload-Platform-CSRF": "wrong"},
    )
    assert (wrong_csrf.status_code, wrong_csrf.json()["code"]) == (403, "forbidden_source")

    cross_site = dash.post(
        "/api/v1/account-login-sessions",
        body,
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
