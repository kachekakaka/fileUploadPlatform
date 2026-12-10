"""扫码登录集成与恢复测试共用的面板同源 + CSRF 客户端及跨仓 Rust 模拟引擎夹具。"""

from contextlib import contextmanager
from dataclasses import replace
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import time

from fastapi.testclient import TestClient
import pytest

from upload_platform.adapters.bilibili.config import EngineConfig
from upload_platform.api.app import create_app
from upload_platform.domain.core import uid

BUE_REAL_ENGINE_SKIP = pytest.mark.skipif(
    not os.getenv("BUE_TEST_EXECUTABLE") or not os.getenv("BUE_HTTP_TEST_MODULE"),
    reason="requires actual fixture Rust engine and local HTTP fixture module",
)


class DashboardLoginClient:
    """封装现行网页面板同源 + CSRF 扫码会话请求，兼容 TestClient 与 httpx.Client。"""

    def __init__(self, raw, origin, *, auto_refresh=True):
        self.raw = raw
        self.origin = origin.rstrip("/")
        self.read_headers = {"Origin": self.origin, "Sec-Fetch-Site": "same-origin"}
        self.write_headers = dict(self.read_headers)
        if auto_refresh:
            self.refresh_csrf()

    def refresh_csrf(self):
        """从 /api/v1/dashboard/session 拉取当前进程有效的 CSRF 令牌。"""
        response = self.raw.get("/api/v1/dashboard/session", headers=self.read_headers)
        assert response.status_code == 200, response.text
        token = response.json()["csrf_token"]
        assert isinstance(token, str) and token
        self.write_headers = {**self.read_headers, "X-Upload-Platform-CSRF": token}
        return token

    def get(self, path, *, headers=None):
        return self.raw.get(path, headers=self.read_headers if headers is None else headers)

    def post(self, path, body=None, *, key=None, headers=None):
        # 每次浅拷贝请求头，保证多线程并发建单时安全。
        merged = dict(self.write_headers if headers is None else headers)
        merged.setdefault("Idempotency-Key", key or uid())
        return self.raw.post(path, json={} if body is None else body, headers=merged)

    def post_session(self, suffix="", body=None, *, key=None, headers=None):
        return self.post(
            "/api/v1/account-login-sessions" + suffix,
            body,
            key=key,
            headers=headers,
        )

    def create_session(self, **body):
        response = self.post_session(body=body)
        assert response.status_code == 202, response.text
        return response.json()["session_id"]

    def wait_session(self, identifier, predicate, *, timeout=25, headers=None):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            response = self.get(f"/api/v1/account-login-sessions/{identifier}", headers=headers)
            assert response.status_code == 200, response.text
            last = response.json()
            if predicate(last):
                return last
            time.sleep(0.05)
        raise AssertionError(f"session did not reach expected state: {last}")


@contextmanager
def open_real_rust_login_env(config, tmp_path, monkeypatch):
    """拉起跨仓 Rust 测试构建与本地 HTTP 模拟服务，返回面板 CSRF 客户端与服务句柄。"""
    executable = Path(os.environ["BUE_TEST_EXECUTABLE"])
    caps = json.loads(subprocess.check_output([str(executable), "capabilities"], text=True))
    assert caps["engine_build_id"].endswith("-fixture")
    capfile = tmp_path / "capabilities.json"
    capfile.write_text(json.dumps(caps), encoding="utf-8")
    engine = EngineConfig(executable, caps["engine_build_id"], tmp_path / "private", capfile, True)
    cfg = replace(config, bilibili=engine)

    spec = importlib.util.spec_from_file_location(
        "gui_http_fixture", os.environ["BUE_HTTP_TEST_MODULE"]
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    fixture = module.server.__wrapped__()
    server = next(fixture)
    try:
        monkeypatch.setenv("BUE_PROTOCOL_FIXTURE", server[0])
        app = create_app(cfg)
        origin = cfg.api_url.rstrip("/")
        with TestClient(app, base_url=origin) as raw:
            yield DashboardLoginClient(raw, origin), server, app, cfg
    finally:
        fixture.close()
