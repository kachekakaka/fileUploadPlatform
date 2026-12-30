"""Google Drive 跨仓真实 Rust 引擎（protocol-fixture）+ 本机回环模拟服务全链路集成与崩溃恢复测试（覆盖 G01–G07）。"""

import base64
from dataclasses import replace
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import insert, update

from upload_platform.adapters.gdrive.config import GDriveEngineConfig
from upload_platform.api.app import create_app
from upload_platform.application.accounts import Accounts
from upload_platform.application.contracts import (
    DirectoryResolutionRequest,
    Empty,
    ResolutionRequest,
    Submission,
)
from upload_platform.application.login_sessions import validate_google_oauth_url
from upload_platform.application.service import Service
from upload_platform.config import Config
from upload_platform.domain.core import Problem, uid
from upload_platform.execution.job_observer import JobObserver
from upload_platform.execution.leases import ExecutionStore
from upload_platform.execution.runtime import Supervisor
from upload_platform.infrastructure import database as db


def _find_gdrive_fixture_exe() -> Path | None:
    workspace_parent = Path(__file__).resolve().parents[3]
    for candidate in (
        workspace_parent
        / "fileUploadPlatform_tmp"
        / "gdrive-p0-20261230"
        / "target"
        / "debug"
        / "gdrive-upload-engine.exe",
        workspace_parent / "gdrive-upload-engine" / "target" / "debug" / "gdrive-upload-engine.exe",
    ):
        if candidate.is_file():
            return candidate
    return None


LIVE_20_DIGIT_UID = "16789980335158611646"
REAL_ROOT_ID = "0AOzRootFolderRealId01"


class MockGoogleDriveServer:
    """线程安全的本机回环模拟 Google OAuth 2.0 + Drive REST API v3 服务（同时记录请求计数与分块偏移）。"""

    def __init__(self):
        self.lock = threading.RLock()
        self.current_uid = LIVE_20_DIGIT_UID
        self.current_display_name = "Alice Test (alice@example.com)"
        self.current_email = "alice@example.com"
        self.valid_access_token = "ya29.valid_token_v1"
        self.token_to_uid: dict[str, str] = {self.valid_access_token: LIVE_20_DIGIT_UID}
        self.oauth_issued_counter = 0
        self.token_mode = "ok"  # "ok" | "invalid_client" | "invalid_grant"
        self.refresh_count = 0
        self.id_counter = 100
        self.force_sparse_first_dedup_page = False
        self.drop_tail_commit_response = False
        self.drop_tail_actually_commits = True
        self.drop_mkdir_without_commit = False
        self.on_non_tail_chunk = None
        self.objects: dict[str, dict] = {
            REAL_ROOT_ID: {
                "id": REAL_ROOT_ID,
                "name": "My Drive",
                "mimeType": "application/vnd.google-apps.folder",
                "parents": [],
                "ownedByMe": True,
                "driveId": None,
                "trashed": False,
                "capabilities": {"canAddChildren": True},
            }
        }
        self.sessions: dict[str, dict] = {}
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self.port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)

    def add_folder(
        self,
        folder_id: str,
        name: str,
        parent_id: str = REAL_ROOT_ID,
        *,
        owned_by_me: bool = True,
        writable: bool = True,
        trashed: bool = False,
        drive_id: str | None = None,
    ) -> dict:
        with self.lock:
            obj = {
                "id": folder_id,
                "name": name,
                "mimeType": "application/vnd.google-apps.folder",
                "parents": [parent_id],
                "ownedByMe": owned_by_me,
                "driveId": drive_id,
                "trashed": trashed,
                "capabilities": {"canAddChildren": writable},
            }
            self.objects[folder_id] = obj
            return obj

    def _make_handler(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def _send_json(self, status: int, payload: dict, extra_headers: dict | None = None):
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _check_bearer(self) -> str | None:
                auth = self.headers.get("Authorization", "")
                if not auth.startswith("Bearer "):
                    self._send_json(401, {"error": {"code": 401, "message": "Invalid Credentials"}})
                    return None
                tok = auth[len("Bearer ") :].strip()
                with outer.lock:
                    owner_uid = outer.token_to_uid.get(tok)
                if owner_uid is None:
                    self._send_json(401, {"error": {"code": 401, "message": "Invalid Credentials"}})
                    return None
                return owner_uid

            def do_POST(self):
                parsed = urlsplit(self.path)
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length) if length > 0 else b""
                qp = parse_qs(parsed.query)

                if parsed.path == "/token":
                    form = parse_qs(raw_body.decode("utf-8"))
                    with outer.lock:
                        if outer.token_mode == "invalid_client":
                            self._send_json(401, {"error": "invalid_client"})
                            return
                        if outer.token_mode == "invalid_grant":
                            self._send_json(400, {"error": "invalid_grant"})
                            return
                        grant_type = form.get("grant_type", [""])[0]
                        if grant_type == "refresh_token":
                            outer.refresh_count += 1
                            issued_tok = f"ya29.refreshed_{outer.refresh_count}"
                            outer.valid_access_token = issued_tok
                            outer.token_to_uid[issued_tok] = outer.current_uid
                        else:
                            outer.oauth_issued_counter += 1
                            issued_tok = f"ya29.oauth_{outer.oauth_issued_counter}"
                            outer.token_to_uid[issued_tok] = outer.current_uid
                            if outer.current_uid == LIVE_20_DIGIT_UID:
                                outer.valid_access_token = issued_tok
                        self._send_json(
                            200,
                            {
                                "access_token": issued_tok,
                                "refresh_token": "1//0g-mock-refresh-token",
                                "expires_in": 3600,
                                "token_type": "Bearer",
                            },
                        )
                    return

                if not self._check_bearer():
                    return

                if parsed.path == "/upload/drive/v3/files" and qp.get("uploadType") == [
                    "resumable"
                ]:
                    meta = json.loads(raw_body.decode("utf-8"))
                    total_len = int(self.headers.get("X-Upload-Content-Length", "0"))
                    sid = uuid4().hex
                    parents = [
                        REAL_ROOT_ID if p == "root" else p
                        for p in (meta.get("parents") or ["root"])
                    ]
                    with outer.lock:
                        file_id = meta.get("id") or f"genFileId_{outer.id_counter}"
                        if file_id in outer.objects:
                            self._send_json(
                                409,
                                {
                                    "error": {
                                        "code": 409,
                                        "errors": [{"reason": "fileIdInUse"}],
                                    }
                                },
                            )
                            return
                        outer.sessions[sid] = {
                            "id": file_id,
                            "name": meta["name"],
                            "parents": parents,
                            "expected_size": total_len,
                            "buffer": bytearray(),
                            "committed": False,
                            "expired": False,
                        }
                    loc = f"{outer.base_url}/upload/session/{sid}"
                    self._send_json(200, {}, {"Location": loc})
                    return

                if parsed.path == "/drive/v3/files":
                    meta = json.loads(raw_body.decode("utf-8"))
                    parents = [
                        REAL_ROOT_ID if p == "root" else p
                        for p in (meta.get("parents") or ["root"])
                    ]
                    mime = meta.get("mimeType") or "application/octet-stream"
                    is_folder = mime == "application/vnd.google-apps.folder"
                    with outer.lock:
                        if is_folder and outer.drop_mkdir_without_commit:
                            outer.drop_mkdir_without_commit = False
                            self._send_json(503, {"error": "simulated_mkdir_gateway_drop"})
                            return
                        file_id = meta.get("id") or f"genObj_{outer.id_counter}"
                        outer.id_counter += 1
                        if file_id in outer.objects:
                            self._send_json(
                                409,
                                {
                                    "error": {
                                        "code": 409,
                                        "errors": [{"reason": "fileIdInUse"}],
                                    }
                                },
                            )
                            return
                        obj = {
                            "id": file_id,
                            "name": meta["name"],
                            "mimeType": mime,
                            "parents": parents,
                            "ownedByMe": True,
                            "driveId": None,
                            "trashed": False,
                            "capabilities": {"canAddChildren": is_folder},
                        }
                        if not is_folder:
                            obj["size"] = "0"
                            obj["md5Checksum"] = "d41d8cd98f00b204e9800998ecf8427e"
                        outer.objects[file_id] = obj
                    self._send_json(200, obj)
                    return

                self._send_json(404, {"error": "unknown_post"})

            def do_PUT(self):
                parsed = urlsplit(self.path)
                if not parsed.path.startswith("/upload/session/"):
                    self._send_json(404, {"error": "unknown_put"})
                    return
                sid = parsed.path.rsplit("/", 1)[-1]
                length = int(self.headers.get("Content-Length", "0"))
                chunk = self.rfile.read(length) if length > 0 else b""
                cr = self.headers.get("Content-Range", "")

                with outer.lock:
                    sess = outer.sessions.get(sid)
                    if sess is None or sess.get("expired"):
                        self._send_json(404, {"error": "session_not_found"})
                        return
                    if cr.startswith("bytes */"):
                        if sess["committed"]:
                            self._send_json(200, outer.objects[sess["id"]])
                            return
                        cur = len(sess["buffer"])
                        hdrs = {"Range": f"bytes=0-{cur - 1}"} if cur > 0 else {}
                        self.send_response(308)
                        self.send_header("Content-Length", "0")
                        for k, v in hdrs.items():
                            self.send_header(k, v)
                        self.end_headers()
                        return

                    # bytes start-end/total
                    range_part, total_str = cr.replace("bytes ", "").split("/")
                    start_s, end_s = range_part.split("-")
                    start_off, end_off, total_sz = int(start_s), int(end_s), int(total_str)
                    if start_off == len(sess["buffer"]):
                        sess["buffer"].extend(chunk)
                    is_tail = (end_off + 1) == total_sz
                    if not is_tail:
                        cb = outer.on_non_tail_chunk
                        cur = len(sess["buffer"])
                    else:
                        cb = None
                        cur = 0
                if not is_tail:
                    if cb is not None:
                        cb()
                    self.send_response(308)
                    self.send_header("Content-Length", "0")
                    self.send_header("Range", f"bytes=0-{cur - 1}")
                    self.end_headers()
                    return
                with outer.lock:
                    sess = outer.sessions[sid]

                    # Tail chunk!
                    if outer.drop_tail_commit_response:
                        outer.drop_tail_commit_response = False
                        if outer.drop_tail_actually_commits:
                            obj = {
                                "id": sess["id"],
                                "name": sess["name"],
                                "mimeType": "application/octet-stream",
                                "size": str(len(sess["buffer"])),
                                "parents": sess["parents"],
                                "ownedByMe": True,
                                "driveId": None,
                                "trashed": False,
                                "md5Checksum": "mockmd5tail",
                            }
                            outer.objects[sess["id"]] = obj
                            sess["committed"] = True
                        else:
                            # Roll back tail bytes to simulate disconnect before server commit (308 state!)
                            del sess["buffer"][start_off:]
                        self._send_json(503, {"error": "simulated_gateway_drop_on_tail"})
                        return

                    obj = {
                        "id": sess["id"],
                        "name": sess["name"],
                        "mimeType": "application/octet-stream",
                        "size": str(len(sess["buffer"])),
                        "parents": sess["parents"],
                        "ownedByMe": True,
                        "driveId": None,
                        "trashed": False,
                        "md5Checksum": "mockmd5ok",
                    }
                    outer.objects[sess["id"]] = obj
                    sess["committed"] = True
                    self._send_json(200, obj)

            def do_DELETE(self):
                parsed = urlsplit(self.path)
                if parsed.path.startswith("/upload/session/"):
                    sid = parsed.path.rsplit("/", 1)[-1]
                    with outer.lock:
                        outer.sessions.pop(sid, None)
                    self.send_response(499)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self._send_json(404, {})

            def do_GET(self):
                authed_uid = self._check_bearer()
                if not authed_uid:
                    return
                parsed = urlsplit(self.path)
                qp = parse_qs(parsed.query)

                if parsed.path == "/drive/v3/about":
                    with outer.lock:
                        self._send_json(
                            200,
                            {
                                "user": {
                                    "permissionId": authed_uid,
                                    "displayName": outer.current_display_name,
                                    "emailAddress": outer.current_email,
                                }
                            },
                        )
                    return

                if parsed.path == "/drive/v3/files/generateIds":
                    count = int(qp.get("count", ["10"])[0])
                    with outer.lock:
                        ids = []
                        for _ in range(count):
                            outer.id_counter += 1
                            ids.append(f"preAllocId_{outer.id_counter:04d}")
                    self._send_json(200, {"ids": ids})
                    return

                if parsed.path == "/drive/v3/files":
                    q = unquote(qp.get("q", [""])[0])
                    page_size = int(qp.get("pageSize", ["100"])[0])
                    page_token = qp.get("pageToken", [None])[0]

                    parent_id = REAL_ROOT_ID
                    if "' in parents" in q:
                        raw_p = q.split("' in parents", 1)[0].lstrip("'")
                        parent_id = REAL_ROOT_ID if raw_p == "root" else raw_p
                    want_name = None
                    if "name = '" in q:
                        after = q.split("name = '", 1)[1]
                        # unescape \' and \\
                        buf = []
                        i = 0
                        while i < len(after):
                            if after[i] == "\\" and i + 1 < len(after):
                                buf.append(after[i + 1])
                                i += 2
                            elif after[i] == "'":
                                break
                            else:
                                buf.append(after[i])
                                i += 1
                        want_name = "".join(buf)
                    folders_only = (
                        "mimeType = 'application/vnd.google-apps.folder'" in q
                        and "name = '" not in q
                    )

                    with outer.lock:
                        matched = []
                        for obj in outer.objects.values():
                            if obj["id"] == REAL_ROOT_ID:
                                continue
                            if obj.get("trashed"):
                                continue
                            if parent_id not in (obj.get("parents") or []):
                                continue
                            if folders_only:
                                if obj.get("mimeType") != "application/vnd.google-apps.folder":
                                    continue
                                if not obj.get("ownedByMe") or obj.get("driveId"):
                                    continue
                            if want_name is not None and obj.get("name") != want_name:
                                continue
                            matched.append(obj)
                        matched.sort(key=lambda x: (x["name"], x["id"]))

                        # 模拟 Google files.list 首页少返 0 条但携带 nextPageToken 的边界行为
                        if (
                            want_name is not None
                            and outer.force_sparse_first_dedup_page
                            and page_token is None
                        ):
                            self._send_json(200, {"files": [], "nextPageToken": "sparse_next"})
                            return
                        if page_token == "sparse_next":
                            start_idx = 0
                        else:
                            start_idx = (
                                int(page_token) if page_token and page_token.isdigit() else 0
                            )
                        slice_items = matched[start_idx : start_idx + page_size]
                        next_tok = (
                            str(start_idx + page_size)
                            if (start_idx + page_size) < len(matched)
                            else None
                        )
                        resp = {"files": slice_items}
                        if next_tok:
                            resp["nextPageToken"] = next_tok
                    self._send_json(200, resp)
                    return

                if parsed.path.startswith("/drive/v3/files/"):
                    fid = unquote(parsed.path.rsplit("/", 1)[-1])
                    lookup = REAL_ROOT_ID if fid == "root" else fid
                    with outer.lock:
                        obj = outer.objects.get(lookup)
                    if obj is None:
                        self._send_json(404, {"error": {"code": 404, "message": "File not found"}})
                    else:
                        self._send_json(200, obj)
                    return

                self._send_json(404, {"error": "unknown_get"})

        return Handler


def _setup_gdrive_config(
    tmp_path: Path, mock_server: MockGoogleDriveServer, *, proxy_url: str | None = None
) -> Config:
    exe = _find_gdrive_fixture_exe()
    if exe is None:
        pytest.skip("requires protocol-fixture gdrive-upload-engine.exe")
    caps_path = tmp_path / "gdrive_caps.json"
    caps_path.write_text(
        json.dumps(
            {
                "engine_build_id": "gdu-0.1.0-fixture",
                "protocol_version": 1,
                "fixture_mode": True,
                "auth_routes": ["oauth_pkce"],
                "login_interaction": {
                    "version": 1,
                    "modes": ["browser_oauth"],
                    "challenge_kind": "oauth_url",
                },
                "supervised_exec": True,
                "chunk_concurrency": 1,
                "implemented_conflict_fail": True,
                "implemented_zero_byte": True,
                "implemented_empty_dir": True,
                "implemented_preallocated_id": True,
                "verified_real_account": False,
                "verified_conflict_fail": False,
                "verified_zero_byte": False,
                "verified_empty_dir": False,
                "verified_cross_process_resume": False,
                "verified_preallocated_id_recovery": False,
                "verified_supervised_exec": False,
            }
        ),
        encoding="utf-8",
    )
    oauth_path = tmp_path / "oauth_client.json"
    oauth_path.write_text(
        json.dumps(
            {
                "installed": {
                    "client_id": "530038973603-mock.apps.googleusercontent.com",
                    "client_secret": "GOCSPX-mock-secret",
                }
            }
        ),
        encoding="utf-8",
    )
    gdrive_cfg = GDriveEngineConfig(
        executable=exe,
        build_id="gdu-0.1.0-fixture",
        state_root=tmp_path / "gdrive-private",
        capabilities_file=caps_path,
        oauth_client_file=oauth_path,
        proxy_url=proxy_url,
        allow_test_engine=True,
        test_arguments=("--fixture-url", mock_server.base_url),
    )
    return Config(
        data_dir=tmp_path / "core",
        heartbeat_seconds=1.0,
        lease_seconds=5.0,
        poll_seconds=0.05,
        gdrive=gdrive_cfg,
    )


def _complete_oauth_login_via_api(client: TestClient, account_id: str | None = None) -> dict:
    headers = {
        "Host": "127.0.0.1:8765",
        "X-Upload-Platform-Client": "gui-bridge-v1",
        "Content-Type": "application/json",
        "Idempotency-Key": str(uuid4()),
    }
    resp = client.post(
        "/api/v1/account-login-sessions",
        headers=headers,
        json={"platform": "gdrive", "account_id": account_id},
    )
    assert resp.status_code == 202, resp.text
    session_id = resp.json()["session_id"]

    # 等待 login_oauth_ready 挑战出现
    deadline = time.monotonic() + 15
    challenge = None
    while time.monotonic() < deadline:
        view = client.get(
            f"/api/v1/account-login-sessions/{session_id}",
            headers={"Host": "127.0.0.1:8765", "X-Upload-Platform-Client": "gui-bridge-v1"},
        ).json()
        if view.get("challenge"):
            challenge = view["challenge"]
            break
        if view.get("outcome"):
            return view
        time.sleep(0.05)
    assert challenge is not None, "未收到 Google OAuth 登录挑战"
    assert challenge["kind"] == "oauth_url"
    auth_url = challenge["auth_url"]
    parsed_auth = urlsplit(auth_url)
    aq = parse_qs(parsed_auth.query)
    assert aq["code_challenge_method"] == ["S256"]
    assert aq["scope"] == ["https://www.googleapis.com/auth/drive"]
    redirect_uri = aq["redirect_uri"][0]
    state = aq["state"][0]

    # 模拟系统浏览器授权后跳回本机随机空闲端口
    import urllib.request

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(f"{redirect_uri}?code=mock_auth_code_123&state={state}", timeout=5) as cb_res:
        assert cb_res.status == 200

    # 等待会话完成
    while time.monotonic() < deadline:
        view = client.get(
            f"/api/v1/account-login-sessions/{session_id}",
            headers={"Host": "127.0.0.1:8765", "X-Upload-Platform-Client": "gui-bridge-v1"},
        ).json()
        if view.get("outcome"):
            return view
        time.sleep(0.05)
    raise AssertionError("Google OAuth 登录会话超时未收尾")


def _drain_execution_queue(supervisor: Supervisor, store: ExecutionStore, max_steps: int = 30):
    for _ in range(max_steps):
        dir_att = store.claim_directory()
        if dir_att:
            supervisor.execute_directory(dir_att)
            continue
        task_att = store.claim()
        if task_att:
            supervisor.execute(task_att)
            continue
        break


def test_oauth_url_whitelist_rejects_javascript_and_phishing_hosts():
    # 生产模式仅接受 https://accounts.google.com/o/oauth2/...
    valid_prod = "https://accounts.google.com/o/oauth2/v2/auth?client_id=abc&redirect_uri=http%3A%2F%2F127.0.0.1%3A55555%2Foauth2%2Fcallback"
    assert validate_google_oauth_url(valid_prod) == valid_prod

    for malicious in (
        "javascript:alert(document.cookie)",
        "https://evil-accounts.google.com.attacker.test/o/oauth2/v2/auth?client_id=1",
        "http://accounts.google.com/o/oauth2/v2/auth?client_id=1",
        "https://user:pass@accounts.google.com/o/oauth2/v2/auth?client_id=1",
        "http://127.0.0.1:18080/o/oauth2/v2/auth?client_id=1",
    ):
        with pytest.raises(ValueError):
            validate_google_oauth_url(malicious, allow_loopback_fixture=False)

    # 即使在 fixture 测试模式下也严禁非 127.0.0.1 或 javascript: 注入
    assert validate_google_oauth_url(
        "http://127.0.0.1:18080/o/oauth2/v2/auth?client_id=1", allow_loopback_fixture=True
    )
    with pytest.raises(ValueError):
        validate_google_oauth_url("javascript:alert(1)", allow_loopback_fixture=True)
    with pytest.raises(ValueError):
        validate_google_oauth_url(
            "https://phishing.example.org/o/oauth2/v2/auth?client_id=1",
            allow_loopback_fixture=True,
        )


class LoopbackForwardProxy:
    """本机回环显式 HTTP 转发代理（校验 Basic 代理口令并统计转发请求数，零环境变量依赖）。"""

    def __init__(self, expected_user: str, expected_password: str):
        self.expected_auth = "Basic " + base64.b64encode(
            f"{expected_user}:{expected_password}".encode("utf-8")
        ).decode("ascii")
        self.forwarded_count = 0
        self.lock = threading.Lock()
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self.port = self._httpd.server_address[1]
        self.proxy_url = f"http://{expected_user}:{expected_password}@127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)

    def _make_handler(self):
        outer = self

        class ProxyHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def _forward(self):
                if self.headers.get("Proxy-Authorization") != outer.expected_auth:
                    self.send_response(407)
                    self.send_header("Proxy-Authenticate", 'Basic realm="test"')
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                with outer.lock:
                    outer.forwarded_count += 1
                parsed = urlsplit(self.path)
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length > 0 else None
                fwd_headers = {
                    k: v
                    for k, v in self.headers.items()
                    if k.lower() not in ("proxy-authorization", "proxy-connection", "host")
                }
                conn = http.client.HTTPConnection(
                    parsed.hostname or "127.0.0.1", parsed.port or 80, timeout=15
                )
                try:
                    target_path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
                    conn.request(self.command, target_path, body=body, headers=fwd_headers)
                    resp = conn.getresponse()
                    resp_body = resp.read()
                    self.send_response(resp.status)
                    for hk, hv in resp.getheaders():
                        if hk.lower() not in ("transfer-encoding", "connection", "content-length"):
                            self.send_header(hk, hv)
                    self.send_header("Content-Length", str(len(resp_body)))
                    self.end_headers()
                    if resp_body:
                        self.wfile.write(resp_body)
                finally:
                    conn.close()

            do_GET = _forward
            do_POST = _forward
            do_PUT = _forward
            do_DELETE = _forward

        return ProxyHandler


def test_gdrive_oauth_login_uid_mismatch_token_fault_isolation_browse_draft_and_upload(
    tmp_path: Path,
):
    mock_srv = MockGoogleDriveServer()
    proxy_srv = LoopbackForwardProxy("proxyuser", "ProxySecretPass77")
    try:
        mock_srv.add_folder("folder_backup_01", "录播备份")
        mock_srv.add_folder("folder_archive_02", "历史归档")
        mock_srv.add_folder("folder_shared_skip", "他人共享", owned_by_me=False)

        cfg = _setup_gdrive_config(tmp_path, mock_srv, proxy_url=proxy_srv.proxy_url)
        app = create_app(cfg)
        with TestClient(app) as client:
            # 1. 系统能力与平台列表
            caps = client.get(
                "/api/v1/system/capabilities", headers={"Host": "127.0.0.1:8765"}
            ).json()
            assert caps["gui_login"]["by_platform"]["gdrive"]["available"] is True
            platforms = {
                p["id"]: p
                for p in client.get("/api/v1/platforms", headers={"Host": "127.0.0.1:8765"}).json()[
                    "items"
                ]
            }
            assert platforms["gdrive"]["enabled"] is True
            assert platforms["gdrive"]["capabilities"]["remote_directory_browse"] is True

            # 2. G02: OAuth PKCE S256 登录成功绑定 20 位 permissionId
            done_login = _complete_oauth_login_via_api(client)
            assert done_login["outcome"] == "succeeded", done_login
            acct_summary = done_login["account_summary"]
            assert acct_summary["platform"] == "gdrive"
            assert acct_summary["remote_user_id"] == LIVE_20_DIGIT_UID
            assert acct_summary["availability"] == "ready"
            account_id = acct_summary["id"]

            # G02: 换另一 Google 账号对原账号发起重登，必须报 UID_MISMATCH 且原账号保持 ready
            mock_srv.current_uid = "99998888777766665555"
            mismatch_login = _complete_oauth_login_via_api(client, account_id=account_id)
            assert mismatch_login["outcome"] == "failed"
            assert mismatch_login["error"]["code"] == "UID_MISMATCH"
            mock_srv.current_uid = LIVE_20_DIGIT_UID

            accts = client.get(
                "/api/v1/accounts?view=summary", headers={"Host": "127.0.0.1:8765"}
            ).json()["items"]
            gd_acct = next(a for a in accts if a["id"] == account_id)
            assert gd_acct["availability"] == "ready"

            # 3. G04: 分页浏览个人云盘目录（自动过滤非本人拥有的共享目录）与偏好保存
            page1 = client.get(
                f"/api/v1/accounts/{account_id}/remote-directories?dir=/&page_size=1",
                headers={"Host": "127.0.0.1:8765"},
            ).json()
            assert len(page1["items"]) == 1
            assert page1["next_page_token"] is not None
            page2 = client.get(
                f"/api/v1/accounts/{account_id}/remote-directories?dir=/&page_size=2&page_token={page1['next_page_token']}",
                headers={"Host": "127.0.0.1:8765"},
            ).json()
            all_names = [x["server_filename"] for x in page1["items"] + page2["items"]]
            assert all_names == ["历史归档", "录播备份"]
            backup_entry = next(
                x for x in page1["items"] + page2["items"] if x["server_filename"] == "录播备份"
            )
            assert backup_entry["fs_id"] == "folder_backup_01"
            assert proxy_srv.forwarded_count > 0

            # H2 防护：浏览非根目录却不带 parent_id 必须拒绝（422 invalid_path），禁止把根目录子项错拼到非根路径下
            unanchored_browse = client.get(
                f"/api/v1/accounts/{account_id}/remote-directories?dir=/录播备份",
                headers={"Host": "127.0.0.1:8765"},
            )
            assert unanchored_browse.status_code == 422
            assert unanchored_browse.json()["code"] == "invalid_path"

            cli_headers = {
                "Host": "127.0.0.1:8765",
                "X-Upload-Platform-Client": "cli-v1",
                "Content-Type": "application/json",
                "Idempotency-Key": str(uuid4()),
            }
            pref_res = client.patch(
                f"/api/v1/accounts/{account_id}/preferences",
                headers=cli_headers,
                json={
                    "default_remote_directory": "/录播备份",
                    "default_remote_directory_id": "folder_backup_01",
                },
            )
            assert pref_res.status_code == 200, pref_res.text
            assert (
                pref_res.json()["preferences"]["default_remote_directory_id"] == "folder_backup_01"
            )

            # 4. G03: OAUTH_CLIENT_INVALID（配置故障）绝不把正常账号标为 credential_invalid；
            #         仅 invalid_grant 才写入 credential_invalid 阻塞账号
            with app.state.database.transaction() as conn:
                acct_row = db.get(conn, db.accounts, account_id)
            cred_file = cfg.gdrive.state_root / "credentials" / acct_row["credential_reference"]
            cred_json = json.loads(cred_file.read_text(encoding="utf-8"))
            cred_json["expires_at"] = 0
            cred_file.write_text(json.dumps(cred_json), encoding="utf-8")

            mock_srv.token_mode = "invalid_client"
            err_browse = client.get(
                f"/api/v1/accounts/{account_id}/remote-directories?dir=/",
                headers={"Host": "127.0.0.1:8765"},
            )
            assert err_browse.status_code in (409, 503)
            # 账号绝不能因客户端配置故障被废掉！
            accts_after_cfg_err = client.get(
                "/api/v1/accounts?view=summary", headers={"Host": "127.0.0.1:8765"}
            ).json()["items"]
            assert (
                next(a for a in accts_after_cfg_err if a["id"] == account_id)["availability"]
                == "ready"
            )

            # H3: Worker 启动自动核验遇暂态/配置错误写入 credential_unverified 时必须记录 retry_at 支持自动退避复核
            accounts_svc = Accounts(Service(app.state.database))
            cred_json_auto = json.loads(cred_file.read_text(encoding="utf-8"))
            cred_json_auto["expires_at"] = 0
            cred_file.write_text(json.dumps(cred_json_auto), encoding="utf-8")
            mock_srv.token_mode = "invalid_client"
            accounts_svc.startup_validate()
            accounts_svc.run_automatic_once()
            accts_unverified = client.get(
                "/api/v1/accounts?view=summary", headers={"Host": "127.0.0.1:8765"}
            ).json()["items"]
            unv_acct = next(a for a in accts_unverified if a["id"] == account_id)
            assert "credential_unverified" in unv_acct["block_reasons"]
            assert "credential_invalid" not in unv_acct["block_reasons"]
            with app.state.database.transaction() as conn:
                unv_block = db.one(
                    conn,
                    db.account_blocks.select().where(
                        db.account_blocks.c.account_id == account_id,
                        db.account_blocks.c.reason == "credential_unverified",
                    ),
                )
                maint_row = db.get(conn, db.account_maintenance, unv_block["id"])
                assert "retry_at" in maint_row["execution"]
                conn.execute(
                    update(db.account_maintenance)
                    .where(db.account_maintenance.c.id == maint_row["id"])
                    .values(execution={**maint_row["execution"], "retry_at": 0.0})
                )
            mock_srv.token_mode = "ok"
            accounts_svc.run_automatic_once()
            accts_auto_recovered = client.get(
                "/api/v1/accounts?view=summary", headers={"Host": "127.0.0.1:8765"}
            ).json()["items"]
            assert (
                next(a for a in accts_auto_recovered if a["id"] == account_id)["availability"]
                == "ready"
            )
            ok_browse = client.get(
                f"/api/v1/accounts/{account_id}/remote-directories?dir=/",
                headers={"Host": "127.0.0.1:8765"},
            )
            assert ok_browse.status_code == 200
            assert mock_srv.refresh_count >= 1

            # 进一步验证 invalid_grant（真实账号授权被撤回）会写入 credential_invalid 阻断账号，重登原号后解除阻断
            cred_json2 = json.loads(cred_file.read_text(encoding="utf-8"))
            cred_json2["expires_at"] = 0
            cred_file.write_text(json.dumps(cred_json2), encoding="utf-8")
            mock_srv.token_mode = "invalid_grant"
            revoked_browse = client.get(
                f"/api/v1/accounts/{account_id}/remote-directories?dir=/",
                headers={"Host": "127.0.0.1:8765"},
            )
            assert revoked_browse.status_code == 409
            accts_revoked = client.get(
                "/api/v1/accounts?view=summary", headers={"Host": "127.0.0.1:8765"}
            ).json()["items"]
            revoked_acct = next(a for a in accts_revoked if a["id"] == account_id)
            assert revoked_acct["availability"] == "blocked"
            assert "credential_invalid" in revoked_acct["block_reasons"]

            mock_srv.token_mode = "ok"
            relogin_ok = _complete_oauth_login_via_api(client, account_id=account_id)
            assert relogin_ok["outcome"] == "succeeded", relogin_ok
            assert relogin_ok["account_summary"]["availability"] == "ready"

            # 5. 面板草稿预览（/dashboard/cloud-drafts/preview）+ 选定 folder_id 提交 + 空目录/0字节/分块文件全链路上传
            src_root = tmp_path / "local_project"
            (src_root / "empty_dir").mkdir(parents=True)
            (src_root / "sub").mkdir(parents=True)
            (src_root / "sub" / "zero.txt").write_bytes(b"")
            payload_bytes = b"GDRIVE-STREAM-CHUNK-" * 20000  # ~400 KiB
            (src_root / "sub" / "data.bin").write_bytes(payload_bytes)

            dep_id = client.get("/api/v1/system/health", headers={"Host": "127.0.0.1:8765"}).json()[
                "deployment_id"
            ]
            dash_headers = {
                "Host": "127.0.0.1:8765",
                "Origin": "http://127.0.0.1:8765",
                "Sec-Fetch-Site": "same-origin",
                "X-Upload-Platform-Deployment": dep_id,
            }
            csrf = client.get("/api/v1/dashboard/session", headers=dash_headers).json()[
                "csrf_token"
            ]
            dash_write_headers = {
                **dash_headers,
                "X-Upload-Platform-CSRF": csrf,
                "Content-Type": "application/json",
            }
            draft_resp = client.post(
                "/api/v1/dashboard/cloud-drafts/preview",
                headers=dash_write_headers,
                json={
                    "account_id": account_id,
                    "remote_directory": "/录播备份",
                    "remote_directory_id": "folder_backup_01",
                    "paths": [str(src_root)],
                    "keep_top_directory": True,
                },
            )
            assert draft_resp.status_code == 200, draft_resp.text
            draft_data = draft_resp.json()
            assert not (src_root / "upload.yaml").exists()
            assert draft_data["summary"]["empty_directory_count"] == 1
            assert draft_data["summary"]["zero_byte_count"] == 1
            assert any("Google Drive" in w for w in draft_data["warnings"])

            sub_resp = client.post(
                "/api/v1/submissions",
                headers={
                    "Host": "127.0.0.1:8765",
                    "Content-Type": "application/json",
                    "Idempotency-Key": str(uuid4()),
                },
                json={
                    "preview_id": draft_data["preview_id"],
                    "source": {"application": "dashboard_manual", "kind": "gdrive_file_set"},
                },
            )
            assert sub_resp.status_code == 201, sub_resp.text
            batch_id = sub_resp.json()["batch_id"]

            store = ExecutionStore(app.state.database)
            store.register()
            supervisor = Supervisor(store)
            _drain_execution_queue(supervisor, store)

            batch_detail = client.get(
                f"/api/v1/batches/{batch_id}",
                headers={"Host": "127.0.0.1:8765"},
            ).json()
            assert batch_detail["status"] == "SUCCEEDED", batch_detail
            dir_ops_by_path = {d["remote_path"]: d for d in batch_detail["directory_operations"]}
            assert dir_ops_by_path["/录播备份"]["result_source"] == "already_exists_dir"
            assert dir_ops_by_path["/录播备份"]["remote_fs_id"] == "folder_backup_01"
            sub_dir_id = dir_ops_by_path["/录播备份/local_project/sub"]["remote_fs_id"]
            assert sub_dir_id and sub_dir_id != "folder_backup_01"

            # 核对云端子文件确实直传到了 sub_dir_id 父目录下！
            for t in batch_detail["tasks"]:
                td = client.get(
                    f"/api/v1/tasks/{t['id']}", headers={"Host": "127.0.0.1:8765"}
                ).json()
                rc_ev = td["receipt"]["evidence"]
                created_obj = mock_srv.objects[rc_ev["remote_fs_id"]]
                assert created_obj["parents"] == [sub_dir_id]

            # 6. 事后远端查询（任务与目录均支持按精确 file_id 查回）
            sample_task_id = batch_detail["tasks"][0]["id"]
            q_task = client.post(
                f"/api/v1/tasks/{sample_task_id}/query",
                headers={**cli_headers, "Idempotency-Key": str(uuid4())},
                json={},
            )
            assert q_task.status_code == 200, q_task.text
            assert q_task.json()["result"]["exists"] is True

            sample_dir_id = dir_ops_by_path["/录播备份/local_project/sub"]["id"]
            q_dir = client.post(
                f"/api/v1/directory-operations/{sample_dir_id}/query",
                headers={**cli_headers, "Idempotency-Key": str(uuid4())},
                json={},
            )
            assert q_dir.status_code == 200, q_dir.text
            assert q_dir.json()["result"]["is_dir"] is True

            # Standards #1 红线核验：远端查询 HTTP 响应与 SQLite 落盘均不得泄露 oauth_client_file 或未脱敏 proxy_url 密码
            q_task_list = client.get(
                f"/api/v1/tasks/{sample_task_id}/queries",
                headers={"Host": "127.0.0.1:8765"},
            )
            q_dir_list = client.get(
                f"/api/v1/directory-operations/{sample_dir_id}/queries",
                headers={"Host": "127.0.0.1:8765"},
            )
            for raw_text in (q_task.text, q_dir.text, q_task_list.text, q_dir_list.text):
                assert "ProxySecretPass77" not in raw_text
                assert "oauth_client.json" not in raw_text
            with closing_sqlite(cfg.database) as raw_conn:
                dump_sql = "\n".join(raw_conn.iterdump())
            assert "ProxySecretPass77" not in dump_sql
            assert "oauth_client.json" not in dump_sql
    finally:
        proxy_srv.close()
        mock_srv.close()


def closing_sqlite(path: Path):
    from contextlib import closing

    return closing(sqlite3.connect(path))


def test_gdrive_crash_resume_mtime_guard_finalize_probe_parent_drift_and_manual_dir_resolve(
    tmp_path: Path,
):
    mock_srv = MockGoogleDriveServer()
    try:
        cfg = _setup_gdrive_config(tmp_path, mock_srv)
        database = db.Database(cfg)
        database.initialize()
        observer = JobObserver(database)
        observer.start()
        if os.name == "nt":
            assert observer.thread is not None and observer.thread.is_alive()
        service = Service(database)

        # 直接写入已验证凭据与 Google Drive 账号
        op_login_id = uid()
        cred_ref = f"{LIVE_20_DIGIT_UID}-{op_login_id}.json"
        cred_dir = cfg.gdrive.state_root / "credentials"
        cred_dir.mkdir(parents=True, exist_ok=True)
        (cred_dir / cred_ref).write_text(
            json.dumps(
                {
                    "uid": LIVE_20_DIGIT_UID,
                    "display_name": "GDrive Test",
                    "email": "alice@example.com",
                    "access_token": mock_srv.valid_access_token,
                    "refresh_token": "1//0g-refresh",
                    "expires_at": int(time.time()) + 3600,
                    "root_folder_id": REAL_ROOT_ID,
                }
            ),
            encoding="utf-8",
        )
        acct_id = uid()
        with database.transaction() as conn:
            conn.execute(
                insert(db.accounts).values(
                    id=acct_id,
                    platform="gdrive",
                    reference=f"gdrive:{LIVE_20_DIGIT_UID}",
                    display_name="GDrive Test",
                    concurrency_limit=1,
                    remote_user_id=LIVE_20_DIGIT_UID,
                    credential_reference=cred_ref,
                    enabled=True,
                    preferences={"root_folder_id": REAL_ROOT_ID},
                )
            )

        store = ExecutionStore(database)
        store.register()

        # --- 场景 A: G05 查重首页少返续翻 + 手写 3 层基准目录 + G06 分块强杀跨进程 308 续传 ---
        media_dir = tmp_path / "media_a"
        media_dir.mkdir()
        big_file = media_dir / "big.bin"
        # 18 MiB -> 按默认 8 MiB 分 3 块（第 1 块后模拟崩溃，恢复后经 308 续传剩余 2 块）
        big_bytes = os.urandom(18 * 1024 * 1024)
        big_file.write_bytes(big_bytes)

        work_a = uid()
        manifest_a = {
            "version": 2,
            "work": {"id": work_a, "ready": True, "title": "跨进程续传测试"},
            "assets": {"files": [{"id": "f_big", "path": "big.bin"}]},
            "upload_units": [
                {
                    "id": "u_gd",
                    "mode": "file_set",
                    "files": [{"asset": "f_big", "relative_path": "big.bin"}],
                    "targets": [
                        {
                            "platform": "gdrive",
                            "account": f"gdrive:{LIVE_20_DIGIT_UID}",
                            "options": {
                                "remote_directory": "/L1/L2/L3",
                                "conflict_policy": "fail",
                            },
                        }
                    ],
                }
            ],
        }
        from upload_platform.application.contracts import Manifest, Registration

        service.registration(
            uid(),
            Registration(directory=str(media_dir), manifest=Manifest.model_validate(manifest_a)),
        )
        _, sub_a = service.submit(
            work_a,
            uid(),
            Submission(directory=str(media_dir), manifest=Manifest.model_validate(manifest_a)),
        )
        base_dir_op_id = sub_a["directory_operations"][0]["directory_operation_id"]
        task_a_id = sub_a["tasks"][0]["task_id"]

        # 1) 执行 3 层手写基准目录 /L1/L2/L3
        supervisor_ok = Supervisor(store)
        dir_att_a = store.claim_directory()
        assert dir_att_a is not None
        supervisor_ok.execute_directory(dir_att_a)
        dir_a_done = service.directory_operation(base_dir_op_id)
        assert dir_a_done["status"] == "SUCCEEDED"
        l3_folder_id = dir_a_done["remote_fs_id"]
        assert l3_folder_id is not None

        # 2) 配置引擎在第 1 块后模拟崩溃退出（不写 result.json），随后走 Supervisor 恢复 -> RETRY_WAIT
        stop1_gdrive = replace(
            cfg.gdrive,
            test_arguments=("--fixture-url", mock_srv.base_url, "--stop-after-chunks", "1"),
        )
        stop1_store = ExecutionStore(db.Database(replace(cfg, gdrive=stop1_gdrive)))
        stop1_store.register()
        stop1_sup = Supervisor(stop1_store)
        att1 = stop1_store.claim()
        assert att1 is not None and att1["task_id"] == task_a_id
        stop1_sup.execute(att1)
        stop1_store.database.close()

        # 未进入尾块 finalize_intent，恢复为 RETRY_WAIT
        task_after_crash1 = service.task(task_a_id)
        assert task_after_crash1["status"] == "RETRY_WAIT"
        with database.transaction() as conn:
            conn.execute(
                update(db.tasks).where(db.tasks.c.id == task_a_id).values(next_attempt_at=0.0)
            )

        # 3) Attempt 2 使用正常引擎：自动经 308 Range 探针从 8 MiB 偏移续传剩余 2 块并成功！
        att2 = store.claim()
        assert att2 is not None and att2["attempt_number"] == 2
        supervisor_ok.execute(att2)
        task_a_done = service.task(task_a_id)
        assert task_a_done["status"] == "SUCCEEDED"
        rc_a = task_a_done["receipt"]["evidence"]
        assert rc_a["resumed_chunks"] == 1
        assert rc_a["uploaded_chunks"] == 2
        assert rc_a["size"] == len(big_bytes)

        # 4) G05: 模拟首页少返 0 条带 nextPageToken，再次传同名文件必须续翻检出 REMOTE_FILE_EXISTS
        mock_srv.force_sparse_first_dedup_page = True
        work_dup = uid()
        manifest_dup = {
            **manifest_a,
            "work": {"id": work_dup, "ready": True, "title": "同名查重续翻"},
        }
        service.registration(
            uid(),
            Registration(directory=str(media_dir), manifest=Manifest.model_validate(manifest_dup)),
        )
        _, sub_dup = service.submit(
            work_dup,
            uid(),
            Submission(directory=str(media_dir), manifest=Manifest.model_validate(manifest_dup)),
        )
        _drain_execution_queue(supervisor_ok, store)
        dup_task = service.task(sub_dup["tasks"][0]["task_id"])
        assert dup_task["status"] == "FAILED"
        assert dup_task["attempt"]["result"]["error"]["code"] == "REMOTE_FILE_EXISTS"
        mock_srv.force_sparse_first_dedup_page = False

        # --- 场景 B: G06 强杀后同字节大小但修改 mtime 必须拒绝拼装损坏分片（SOURCE_FILE_CHANGED） ---
        mtime_file = media_dir / "mtime_guard.bin"
        mtime_file.write_bytes(os.urandom(18 * 1024 * 1024))
        work_b = uid()
        manifest_b = {
            "version": 2,
            "work": {"id": work_b, "ready": True, "title": "同大小改mtime拦截"},
            "assets": {"files": [{"id": "f_mt", "path": "mtime_guard.bin"}]},
            "upload_units": [
                {
                    "id": "u_mt",
                    "mode": "file_set",
                    "files": [{"asset": "f_mt", "relative_path": "mtime_guard.bin"}],
                    "targets": [
                        {
                            "platform": "gdrive",
                            "account": f"gdrive:{LIVE_20_DIGIT_UID}",
                            "options": {
                                "remote_directory": "/L1/L2/L3",
                                "remote_directory_id": l3_folder_id,
                                "conflict_policy": "fail",
                            },
                        }
                    ],
                }
            ],
        }
        service.registration(
            uid(),
            Registration(directory=str(media_dir), manifest=Manifest.model_validate(manifest_b)),
        )
        _, sub_b = service.submit(
            work_b,
            uid(),
            Submission(directory=str(media_dir), manifest=Manifest.model_validate(manifest_b)),
        )
        # 先跑基准目录复用
        dir_att_b = store.claim_directory()
        supervisor_ok.execute_directory(dir_att_b)

        stop1_db_b = db.Database(replace(cfg, gdrive=stop1_gdrive))
        stop1_store_b = ExecutionStore(stop1_db_b)
        stop1_store_b.register()
        att_b1 = stop1_store_b.claim()
        Supervisor(stop1_store_b).execute(att_b1)
        stop1_db_b.close()

        # 用完全相同字节大小但不同内容与新 mtime 覆写原件
        st_old = mtime_file.stat()
        mtime_file.write_bytes(os.urandom(18 * 1024 * 1024))
        os.utime(mtime_file, ns=(st_old.st_atime_ns, st_old.st_mtime_ns + 5_000_000_000))
        task_b_id = sub_b["tasks"][0]["task_id"]
        with database.transaction() as conn:
            conn.execute(
                update(db.tasks).where(db.tasks.c.id == task_b_id).values(next_attempt_at=0.0)
            )
        att_b2 = store.claim()
        supervisor_ok.execute(att_b2)
        task_b_done = service.task(task_b_id)
        assert task_b_done["status"] == "FAILED"
        assert task_b_done["attempt"]["result"]["error"]["code"] == "SOURCE_FILE_CHANGED"

        # --- 场景 C: G07 成品窗口（尾块 create_intent 已落盘）200 / 308 / 404 保守恢复与人工处置 ---
        small_c1 = media_dir / "tail_200.bin"
        small_c1.write_bytes(b"TAIL-200-COMMITTED" * 100)
        small_c2 = media_dir / "tail_308.bin"
        small_c2.write_bytes(b"TAIL-308-INCOMPLETE" * 100)
        small_c3 = media_dir / "tail_404.bin"
        small_c3.write_bytes(b"TAIL-404-UNCERTAIN" * 100)

        def _submit_single_file(fname: str) -> str:
            wid = uid()
            mf = {
                "version": 2,
                "work": {"id": wid, "ready": True, "title": fname},
                "assets": {"files": [{"id": "f1", "path": fname}]},
                "upload_units": [
                    {
                        "id": "u1",
                        "mode": "file_set",
                        "files": [{"asset": "f1", "relative_path": fname}],
                        "targets": [
                            {
                                "platform": "gdrive",
                                "account": f"gdrive:{LIVE_20_DIGIT_UID}",
                                "options": {
                                    "remote_directory": "/",
                                    "conflict_policy": "fail",
                                },
                            }
                        ],
                    }
                ],
            }
            service.registration(
                uid(), Registration(directory=str(media_dir), manifest=Manifest.model_validate(mf))
            )
            _, res = service.submit(
                wid,
                uid(),
                Submission(directory=str(media_dir), manifest=Manifest.model_validate(mf)),
            )
            return res["tasks"][0]["task_id"]

        def crash_before_commit(point: str):
            if point == "after_result_before_commit":
                raise RuntimeError("crash_on_tail")

        sup_crash = Supervisor(store, fault=crash_before_commit)

        # C1: 尾块服务端已落成但进程在收到/写出回执前断电崩溃 -> recover 调用 probe-operation 按预绑定 ID 查得 200 自动恢复 SUCCEEDED
        t_c1 = _submit_single_file("tail_200.bin")
        mock_srv.drop_tail_commit_response = True
        mock_srv.drop_tail_actually_commits = True
        att_c1 = store.claim()
        sup_crash.execute(att_c1)
        Path(service.task(t_c1)["attempt"]["execution"]["result_path"]).unlink(missing_ok=True)
        with database.transaction() as conn:
            conn.execute(
                update(db.leases)
                .where(db.leases.c.attempt_id == att_c1["id"])
                .values(expires_at=0.0)
            )
        rec_c1 = store.recovery_claim()
        assert rec_c1 is not None
        supervisor_ok.recover(rec_c1)
        assert service.task(t_c1)["status"] == "SUCCEEDED"

        # C2: 尾块服务端未提交（Session URI 仍处 308）且进程在 finalize_intent 后崩溃（无 result.json）
        #     -> recover 调用 probe-operation 获 308 未完成证明 -> RETRY_WAIT -> 二次补传尾块 SUCCEEDED！
        t_c2 = _submit_single_file("tail_308.bin")
        mock_srv.drop_tail_commit_response = True
        mock_srv.drop_tail_actually_commits = False
        att_c2 = store.claim()
        sup_crash.execute(att_c2)
        # 删除本次临时 result.json 以模拟子进程在发出尾块瞬间断电未写出 result.json
        Path(service.task(t_c2)["attempt"]["execution"]["result_path"]).unlink(missing_ok=True)
        with database.transaction() as conn:
            conn.execute(
                update(db.leases)
                .where(db.leases.c.attempt_id == att_c2["id"])
                .values(expires_at=0.0)
            )
        rec_c2 = store.recovery_claim()
        assert rec_c2 is not None
        supervisor_ok.recover(rec_c2)
        assert service.task(t_c2)["status"] == "RETRY_WAIT"
        with database.transaction() as conn:
            conn.execute(update(db.tasks).where(db.tasks.c.id == t_c2).values(next_attempt_at=0.0))
        supervisor_ok.execute(store.claim())
        assert service.task(t_c2)["status"] == "SUCCEEDED"

        # C3: 尾块已进入 finalize_intent，既无 200 对象也无 308 会话证明（会话 404 + 对象 404）
        #     -> 严禁凭 404 倒推未上传，必须保守保留 UNCERTAIN，并支持文件任务人工处置 resolve！
        t_c3 = _submit_single_file("tail_404.bin")
        mock_srv.drop_tail_commit_response = True
        mock_srv.drop_tail_actually_commits = False
        att_c3 = store.claim()
        sup_crash.execute(att_c3)
        Path(service.task(t_c3)["attempt"]["execution"]["result_path"]).unlink(missing_ok=True)
        with mock_srv.lock:
            for s in mock_srv.sessions.values():
                if s["name"] == "tail_404.bin":
                    s["expired"] = True
        with database.transaction() as conn:
            conn.execute(
                update(db.leases)
                .where(db.leases.c.attempt_id == att_c3["id"])
                .values(expires_at=0.0)
            )
        rec_c3 = store.recovery_claim()
        supervisor_ok.recover(rec_c3)
        t_c3_uncertain = service.task(t_c3)
        assert t_c3_uncertain["status"] == "UNCERTAIN"

        _, resolved_task = service.resolve(
            t_c3,
            uid(),
            ResolutionRequest(
                conclusion="failed",
                reason="已在 Google Drive 核实文件未创建且不在回收站",
                evidence_refs=["gdrive-manual-check-01"],
                expected_task_version=t_c3_uncertain["version"],
            ),
        )
        assert resolved_task["status"] == "FAILED"

        # --- 场景 D: G05 普通提交目录复用漂移拦截 + UNCERTAIN 目录人工确认强制核验远端属性并补写 remote_fs_id ---
        mock_srv.add_folder("folder_drift_a", "同名目录")
        mock_srv.add_folder("folder_drift_b", "同名目录")
        mock_srv.add_folder("folder_unrelated", "其他无关目录")
        f_d1 = media_dir / "d1.txt"
        f_d1.write_bytes(b"hello")
        f_d2 = media_dir / "d2.txt"
        f_d2.write_bytes(b"world")

        work_d = uid()
        mf_d1 = {
            "version": 2,
            "work": {"id": work_d, "ready": True, "title": "目录漂移与人工核验"},
            "assets": {"files": [{"id": "fd1", "path": "d1.txt"}]},
            "upload_units": [
                {
                    "id": "ud",
                    "mode": "file_set",
                    "files": [{"asset": "fd1", "relative_path": "d1.txt"}],
                    "targets": [
                        {
                            "platform": "gdrive",
                            "account": f"gdrive:{LIVE_20_DIGIT_UID}",
                            "options": {
                                "remote_directory": "/同名目录",
                                "remote_directory_id": "folder_drift_a",
                                "conflict_policy": "fail",
                            },
                        }
                    ],
                }
            ],
        }
        service.registration(
            uid(), Registration(directory=str(media_dir), manifest=Manifest.model_validate(mf_d1))
        )
        service.submit(
            work_d,
            uid(),
            Submission(directory=str(media_dir), manifest=Manifest.model_validate(mf_d1)),
        )
        _drain_execution_queue(supervisor_ok, store)

        # 同一作品新提交把 remote_directory_id 改为另一个同名文件夹 folder_drift_b -> 普通提交严禁静默复用旧 folder_drift_a！
        mf_d2 = {
            **mf_d1,
            "assets": {"files": [{"id": "fd1", "path": "d1.txt"}, {"id": "fd2", "path": "d2.txt"}]},
            "upload_units": [
                {
                    "id": "ud",
                    "mode": "file_set",
                    "files": [
                        {"asset": "fd1", "relative_path": "d1.txt"},
                        {"asset": "fd2", "relative_path": "d2.txt"},
                    ],
                    "targets": [
                        {
                            "platform": "gdrive",
                            "account": f"gdrive:{LIVE_20_DIGIT_UID}",
                            "options": {
                                "remote_directory": "/同名目录",
                                "remote_directory_id": "folder_drift_b",
                                "conflict_policy": "fail",
                            },
                        }
                    ],
                }
            ],
        }
        with pytest.raises(Problem) as drift_exc:
            service.submit(
                work_d,
                uid(),
                Submission(directory=str(media_dir), manifest=Manifest.model_validate(mf_d2)),
            )
        assert drift_exc.value.code == "parent_directory_changed"

        # 构造一个真实经由 mkdir_intent 崩溃 + probe 404 恢复为 UNCERTAIN 的目录操作：
        # 验证误传无关文件夹 ID 被拒绝，核验真实匹配文件夹 ID 后成功落库 remote_fs_id！
        work_m = uid()
        mf_m = {
            "version": 2,
            "work": {"id": work_m, "ready": True, "title": "目录人工处置"},
            "assets": {"files": [{"id": "fm1", "path": "d1.txt"}]},
            "upload_units": [
                {
                    "id": "um",
                    "mode": "file_set",
                    "files": [{"asset": "fm1", "relative_path": "d1.txt"}],
                    "targets": [
                        {
                            "platform": "gdrive",
                            "account": f"gdrive:{LIVE_20_DIGIT_UID}",
                            "options": {
                                "remote_directory": "/待人工核验目录",
                                "conflict_policy": "fail",
                            },
                        }
                    ],
                }
            ],
        }
        service.registration(
            uid(), Registration(directory=str(media_dir), manifest=Manifest.model_validate(mf_m))
        )
        _, sub_m = service.submit(
            work_m,
            uid(),
            Submission(directory=str(media_dir), manifest=Manifest.model_validate(mf_m)),
        )
        dir_m_id = sub_m["directory_operations"][0]["directory_operation_id"]
        task_m_id = sub_m["tasks"][0]["task_id"]
        mock_srv.drop_mkdir_without_commit = True
        att_dm = store.claim_directory()
        sup_crash.execute_directory(att_dm)
        with database.transaction() as conn:
            cur_dm = db.get(conn, db.directory_attempts, att_dm["id"])
            Path(cur_dm["execution"]["result_path"]).unlink(missing_ok=True)
            conn.execute(
                update(db.leases)
                .where(db.leases.c.directory_attempt_id == att_dm["id"])
                .values(expires_at=0.0)
            )
        rec_dm = store.recovery_claim_directory()
        assert rec_dm is not None
        supervisor_ok.recover_directory(rec_dm)
        mock_srv.add_folder("folder_manual_ok", "待人工核验目录")

        dir_m_uncertain = service.directory_operation(dir_m_id)
        assert dir_m_uncertain["status"] == "UNCERTAIN"
        assert service.task(task_m_id)["status"] == "BLOCKED"

        # 粘贴名称不匹配的无关文件夹 ID -> 必须拒绝！
        with pytest.raises(Problem):
            service.resolve_directory_operation(
                dir_m_id,
                uid(),
                DirectoryResolutionRequest(
                    conclusion="succeeded",
                    reason="误粘贴了无关目录",
                    evidence_refs=["https://drive.google.com/drive/folders/folder_unrelated"],
                    expected_version=dir_m_uncertain["version"],
                    remote_fs_id="folder_unrelated",
                ),
            )

        # Standards #3 防护：即便此前落过一份有效的 last_observation，若云端该目录随后已被移入回收站，
        # 人工核验必须实时调用 stat-remote-file 拦截，绝不能盲信过期观察快照！
        with database.transaction() as conn:
            conn.execute(
                update(db.directory_operations)
                .where(db.directory_operations.c.id == dir_m_id)
                .values(
                    last_observation={
                        "platform": "gdrive",
                        "verified_uid": LIVE_20_DIGIT_UID,
                        "remote_fs_id": "folder_manual_ok",
                        "exists": True,
                        "trashed": False,
                        "is_dir": True,
                        "owned_by_me": True,
                        "drive_id": None,
                        "writable": True,
                        "name": "待人工核验目录",
                        "parents": [REAL_ROOT_ID],
                    }
                )
            )
        mock_srv.objects["folder_manual_ok"]["trashed"] = True
        with pytest.raises(Problem):
            service.resolve_directory_operation(
                dir_m_id,
                uid(),
                DirectoryResolutionRequest(
                    conclusion="succeeded",
                    reason="云端已移入回收站时尝试凭旧观察蒙混过关",
                    evidence_refs=["https://drive.google.com/drive/folders/folder_manual_ok"],
                    expected_version=service.directory_operation(dir_m_id)["version"],
                    remote_fs_id="folder_manual_ok",
                ),
            )
        mock_srv.objects["folder_manual_ok"]["trashed"] = False

        # 填入真实匹配的 folder_manual_ok -> 经受监督实时核验名称、归属、可写与父目录完全吻合，成功写入 remote_fs_id！
        _, dir_res_ok = service.resolve_directory_operation(
            dir_m_id,
            uid(),
            DirectoryResolutionRequest(
                conclusion="succeeded",
                reason="已核实远端目录存在",
                evidence_refs=["https://drive.google.com/drive/folders/folder_manual_ok"],
                expected_version=dir_m_uncertain["version"],
                remote_fs_id="folder_manual_ok",
            ),
        )
        assert dir_res_ok["status"] == "SUCCEEDED"
        assert service.directory_operation(dir_m_id)["remote_fs_id"] == "folder_manual_ok"

        # 重提此前被阻塞的子文件任务 -> 直接读取补齐的 folder_manual_ok 上传成功！
        _, resub_m = service.submit(
            work_m,
            uid(),
            Submission(directory=str(media_dir), manifest=Manifest.model_validate(mf_m)),
            previous=task_m_id,
        )
        new_task_m = resub_m["tasks"][0]["task_id"]
        _drain_execution_queue(supervisor_ok, store)
        done_m = service.task(new_task_m)
        assert done_m["status"] == "SUCCEEDED"
        assert mock_srv.objects[done_m["receipt"]["evidence"]["remote_fs_id"]]["parents"] == [
            "folder_manual_ok"
        ]

        # --- 场景 E: G06 分块中途主动取消 -> 立即终止引擎子进程树、任务落 CANCELLED 且远端不可见 ---
        cancel_file = media_dir / "cancel_mid_chunk.bin"
        cancel_file.write_bytes(os.urandom(24 * 1024 * 1024))  # 24 MiB -> 3 chunks
        t_cancel = _submit_single_file("cancel_mid_chunk.bin")

        def trigger_cancel_on_chunk1():
            mock_srv.on_non_tail_chunk = None
            service.cancel(t_cancel, uid(), Empty())
            time.sleep(0.25)

        mock_srv.on_non_tail_chunk = trigger_cancel_on_chunk1
        att_cancel = store.claim()
        assert att_cancel is not None and att_cancel["task_id"] == t_cancel
        supervisor_ok.execute(att_cancel)
        assert service.task(t_cancel)["status"] == "CANCELLED"
        assert all(obj.get("name") != "cancel_mid_chunk.bin" for obj in mock_srv.objects.values())

        # --- 场景 F: G05 父目录操作缺失 remote_fs_id 时严禁回退 'root'，必须以 PARENT_FOLDER_ID_MISSING 阻断 ---
        work_f = uid()
        mf_f = {
            "version": 2,
            "work": {"id": work_f, "ready": True, "title": "缺失父ID阻断"},
            "assets": {"files": [{"id": "ff1", "path": "d1.txt"}]},
            "upload_units": [
                {
                    "id": "uf",
                    "mode": "file_set",
                    "files": [{"asset": "ff1", "relative_path": "d1.txt"}],
                    "targets": [
                        {
                            "platform": "gdrive",
                            "account": f"gdrive:{LIVE_20_DIGIT_UID}",
                            "options": {
                                "remote_directory": "/缺失父ID目录",
                                "conflict_policy": "fail",
                            },
                        }
                    ],
                }
            ],
        }
        service.registration(
            uid(), Registration(directory=str(media_dir), manifest=Manifest.model_validate(mf_f))
        )
        _, sub_f = service.submit(
            work_f,
            uid(),
            Submission(directory=str(media_dir), manifest=Manifest.model_validate(mf_f)),
        )
        dir_f_id = sub_f["directory_operations"][0]["directory_operation_id"]
        task_f_id = sub_f["tasks"][0]["task_id"]
        supervisor_ok.execute_directory(store.claim_directory())
        assert service.directory_operation(dir_f_id)["status"] == "SUCCEEDED"
        with database.transaction() as conn:
            conn.execute(
                update(db.directory_operations)
                .where(db.directory_operations.c.id == dir_f_id)
                .values(remote_fs_id=None)
            )
        att_f = store.claim()
        assert att_f is not None and att_f["task_id"] == task_f_id
        supervisor_ok.execute(att_f)
        task_f_done = service.task(task_f_id)
        assert task_f_done["status"] == "FAILED"
        assert task_f_done["attempt"]["error"] == "PARENT_FOLDER_ID_MISSING"

        # --- 场景 G: G05 ② 纯路径遇到 2 个同名目录且未指定 remote_directory_id 时报 AMBIGUOUS_REMOTE_DIRECTORY 并级联 BLOCKED ---
        work_g = uid()
        mf_g = {
            "version": 2,
            "work": {"id": work_g, "ready": True, "title": "重名目录歧义拦截"},
            "assets": {"files": [{"id": "fg1", "path": "d1.txt"}]},
            "upload_units": [
                {
                    "id": "ug",
                    "mode": "file_set",
                    "files": [{"asset": "fg1", "relative_path": "d1.txt"}],
                    "targets": [
                        {
                            "platform": "gdrive",
                            "account": f"gdrive:{LIVE_20_DIGIT_UID}",
                            "options": {
                                "remote_directory": "/同名目录",
                                "conflict_policy": "fail",
                            },
                        }
                    ],
                }
            ],
        }
        service.registration(
            uid(), Registration(directory=str(media_dir), manifest=Manifest.model_validate(mf_g))
        )
        _, sub_g = service.submit(
            work_g,
            uid(),
            Submission(directory=str(media_dir), manifest=Manifest.model_validate(mf_g)),
        )
        dir_g_id = sub_g["directory_operations"][0]["directory_operation_id"]
        task_g_id = sub_g["tasks"][0]["task_id"]
        supervisor_ok.execute_directory(store.claim_directory())
        dir_g_done = service.directory_operation(dir_g_id)
        assert dir_g_done["status"] == "FAILED"
        assert dir_g_done["attempt"]["result"]["error"]["code"] == "AMBIGUOUS_REMOTE_DIRECTORY"
        assert service.task(task_g_id)["status"] == "BLOCKED"
    finally:
        observer.close()
        database.close()
        mock_srv.close()
