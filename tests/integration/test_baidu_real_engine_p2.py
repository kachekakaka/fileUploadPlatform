"""P2 跨仓集成测试：使用真实编译的 baidu-upload-engine (protocol-fixture) 验证扫码、版本凭据、共享名额与两阶段受监督执行。"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import struct
import subprocess
import threading
import time
from urllib.parse import parse_qs, urlparse
import zlib

from fastapi.testclient import TestClient
import pytest

from upload_platform.adapters.baidu.config import BaiduEngineConfig
from upload_platform.api.app import create_app
from upload_platform.application.contracts import Empty, Registration, Submission
from upload_platform.application.login_sessions import validate_png
from upload_platform.application.service import Service
from upload_platform.config import Config
from upload_platform.domain.core import uid
from upload_platform.execution.leases import ExecutionStore
from upload_platform.execution.runtime import Supervisor
from upload_platform.infrastructure import database as db


def _find_fixture_exe() -> Path | None:
    env_path = os.environ.get("BAIDU_FIXTURE_ENGINE_EXE")
    if not env_path:
        return None
    candidate = Path(env_path)
    return candidate if candidate.is_file() else None


def _indexed_1bit_png() -> bytes:
    """构造与真实百度 passport 二维码一致的 1-bit 索引调色板 PNG（color=3, depth=1, PLTE）。"""

    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 8, 8, 1, 3, 0, 0, 0)
    plte = bytes([255, 255, 255, 0, 0, 0])
    scanlines = b"".join(b"\x00\xaa" for _ in range(8))
    idat = zlib.compress(scanlines)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"PLTE", plte)
        + chunk(b"IDAT", idat)
        + chunk(b"IEND", b"")
    )


class MockBaiduFixture:
    """进程内回环百度 PCS HTTP 夹具服务，驱动真实 Rust 引擎走完完整网络协议。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.login_uid = 1516492853
        self.login_username = "baidu_live_tester"
        self.login_bduss = "BDUSS_FIXTURE_V1"
        self.tokens: dict[str, tuple[int, str]] = {
            "BDUSS_FIXTURE_V1": (1516492853, "baidu_live_tester"),
            "BDUSS_WRONG_USER": (999999999, "wrong_user"),
        }
        self.poll_count = 0
        self.dirs: dict[str, dict] = {
            "/": {"fs_id": 0, "path": "/", "server_filename": "/", "size": 0, "isdir": 1}
        }
        self.files: dict[str, dict] = {}
        self.mkdir_calls: list[str] = []
        self.create_calls: list[str] = []
        self.next_fs_id = 500001
        self.qr_png = _indexed_1bit_png()
        self._server = self._start()

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def close(self):
        self._server.shutdown()
        self._server.server_close()

    def _start(self) -> ThreadingHTTPServer:
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def _send(self, code: int, body: bytes, content_type="application/json", extra=None):
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                for k, v in extra or []:
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                parsed = urlparse(self.path)
                q = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                with fixture.lock:
                    if parsed.path == "/v2/api/getqrcode":
                        fixture.poll_count = 0
                        text = 'tangram_guid_1({"imgurl":"passport.baidu.com/v2/api/qrcode?sign=SIGN_P2&lp=pc"})'
                        self._send(
                            200,
                            text.encode("utf-8"),
                            "text/plain",
                            [("Set-Cookie", "BAIDUID=MOCK_BID; Path=/")],
                        )
                        return
                    if parsed.path == "/v2/api/qrcode":
                        self._send(200, fixture.qr_png, "image/png")
                        return
                    if parsed.path == "/channel/unicast":
                        fixture.poll_count += 1
                        if fixture.poll_count == 1:
                            cv = '{"status":1}'
                        else:
                            cv = '{"status":0,"v":"V_P2_OK"}'
                        self._send(200, json.dumps({"errno": 0, "channel_v": cv}).encode("utf-8"))
                        return
                    if parsed.path == "/v3/login/main/qrbdusslogin":
                        self._send(
                            200,
                            b"ok",
                            "text/plain",
                            [("Set-Cookie", f"BDUSS={fixture.login_bduss}; Path=/")],
                        )
                        return
                    if parsed.path == "/rest/2.0/membership/user/info":
                        cookie = self.headers.get("Cookie", "")
                        matched = next(
                            (
                                info
                                for tok, info in fixture.tokens.items()
                                if f"BDUSS={tok}" in cookie
                            ),
                            None,
                        )
                        if matched is not None:
                            body = {
                                "errno": 0,
                                "user_info": {
                                    "uk": matched[0],
                                    "username": matched[1],
                                    "is_vip": 0,
                                    "is_svip": 0,
                                },
                            }
                        else:
                            body = {"errno": -6, "errmsg": "unauthorized"}
                        self._send(200, json.dumps(body).encode("utf-8"))
                        return
                    if parsed.path == "/rest/2.0/xpan/file":
                        target_dir = q.get("dir", "/")
                        if target_dir not in fixture.dirs:
                            self._send(200, json.dumps({"errno": -9, "list": []}).encode("utf-8"))
                            return
                        prefix = "/" if target_dir == "/" else target_dir + "/"
                        entries = []
                        for p, item in {**fixture.dirs, **fixture.files}.items():
                            if p == "/" or not p.startswith(prefix):
                                continue
                            rest = p[len(prefix) :]
                            if "/" not in rest:
                                entries.append(item)
                        self._send(200, json.dumps({"errno": 0, "list": entries}).encode("utf-8"))
                        return
                    if parsed.path == "/rest/2.0/pcs/file":
                        # locateupload
                        self._send(
                            200,
                            json.dumps(
                                {"error_code": 0, "host": fixture.base_url, "servers": []}
                            ).encode("utf-8"),
                        )
                        return
                self._send(404, b"{}")

            def do_POST(self):
                parsed = urlparse(self.path)
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length else b""
                with fixture.lock:
                    if parsed.path == "/api/precreate":
                        form = {k: v[0] for k, v in parse_qs(raw.decode("utf-8")).items()}
                        path = form["path"]
                        if path in fixture.files or path in fixture.dirs:
                            self._send(200, json.dumps({"errno": -8}).encode("utf-8"))
                            return
                        self._send(
                            200,
                            json.dumps(
                                {"errno": 0, "return_type": 1, "uploadid": "UP-P2-001"}
                            ).encode("utf-8"),
                        )
                        return
                    if parsed.path == "/rest/2.0/pcs/superfile2":
                        # Compute exact MD5 of uploaded multipart file body
                        import hashlib

                        ctype = self.headers.get("Content-Type", "")
                        boundary = ctype.split("boundary=")[-1].strip().encode("utf-8")
                        part = raw.split(b"--" + boundary)[1]
                        file_bytes = part.split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n", 1)[0]
                        md5_hex = hashlib.md5(file_bytes).hexdigest()
                        self._send(
                            200, json.dumps({"error_code": 0, "md5": md5_hex}).encode("utf-8")
                        )
                        return
                    if parsed.path == "/api/create":
                        form = {k: v[0] for k, v in parse_qs(raw.decode("utf-8")).items()}
                        path = form["path"]
                        is_dir = form.get("isdir") == "1"
                        if path in fixture.dirs or path in fixture.files:
                            self._send(200, json.dumps({"errno": -8}).encode("utf-8"))
                            return
                        fs_id = fixture.next_fs_id
                        fixture.next_fs_id += 1
                        item = {
                            "fs_id": fs_id,
                            "path": path,
                            "server_filename": path.rsplit("/", 1)[-1],
                            "size": int(form.get("size", "0")),
                            "isdir": 1 if is_dir else 0,
                            "md5": "mock-server-md5" if not is_dir else None,
                        }
                        if is_dir:
                            fixture.dirs[path] = item
                            fixture.mkdir_calls.append(path)
                        else:
                            fixture.files[path] = item
                            fixture.create_calls.append(path)
                        self._send(
                            200,
                            json.dumps(
                                {
                                    "errno": 0,
                                    "fs_id": fs_id,
                                    "path": path,
                                    "size": item["size"],
                                    "md5": item["md5"] or "",
                                    "isdir": item["isdir"],
                                }
                            ).encode("utf-8"),
                        )
                        return
                self._send(404, b"{}")

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv


def _make_baidu_config(tmp_path: Path, exe: Path, fixture_url: str) -> Config:
    caps_out = subprocess.check_output([str(exe), "capabilities"], text=True, encoding="utf-8")
    caps_data = json.loads(caps_out)
    caps_file = tmp_path / "baidu-caps.json"
    caps_file.write_text(json.dumps(caps_data), encoding="utf-8")
    baidu_cfg = BaiduEngineConfig(
        executable=exe,
        build_id=caps_data["engine_build_id"],
        state_root=tmp_path / "baidu-private",
        capabilities_file=caps_file,
        allow_test_engine=True,
        test_arguments=("--fixture-url", fixture_url),
    )
    return Config(tmp_path / "core-runtime", baidu=baidu_cfg)


def test_validate_png_accepts_baidu_1bit_indexed_palette_png():
    import base64

    raw = _indexed_1bit_png()
    assert validate_png(base64.b64encode(raw).decode("ascii")) == raw


def test_p2_baidu_qr_login_relogin_preferences_remote_ls_and_two_phase_supervised_exec(
    tmp_path, clock
):
    exe = _find_fixture_exe()
    if exe is None:
        pytest.skip("requires separately built baidu-upload-engine protocol-fixture executable")

    fixture = MockBaiduFixture()
    cfg = _make_baidu_config(tmp_path, exe, fixture.base_url)
    database = db.Database(cfg)
    database.initialize()
    service = Service(database, clock)
    try:
        with TestClient(
            create_app(cfg, database, service),
            base_url=cfg.api_url,
            headers={"X-Upload-Platform-Client": "cli-v1"},
        ) as api:
            # 1. Capabilities and platform descriptors report Baidu QR login & supervised exec
            caps = api.get("/api/v1/system/capabilities").json()
            assert caps["gui_login"]["available"] is True
            assert "baidu" in caps["gui_login"]["platforms"]
            platforms = {p["id"]: p for p in api.get("/api/v1/platforms").json()["items"]}
            assert platforms["baidu"]["implemented"] is True
            assert platforms["baidu"]["enabled"] is True
            assert platforms["baidu"]["capabilities"]["login"] is True
            assert platforms["baidu"]["capabilities"]["remote_directory_browse"] is True
            assert platforms["baidu"]["capabilities"]["remote_query"] is False
            assert (
                platforms["baidu"]["capabilities"]["verified_execution"] is False
            )  # fixture honest

            # 2. Complete real supervised QR login session -> creates Baidu account with concurrency=1
            created = api.post(
                "/api/v1/account-login-sessions",
                headers={"Idempotency-Key": uid()},
                json={"platform": "baidu"},
            )
            assert created.status_code == 202, created.text
            session_id = created.json()["session_id"]

            deadline = time.monotonic() + 25
            view = None
            while time.monotonic() < deadline:
                view = api.get(f"/api/v1/account-login-sessions/{session_id}").json()
                if view["outcome"] is not None:
                    break
                time.sleep(0.1)
            assert view is not None and view["outcome"] == "succeeded", view
            assert view["platform"] == "baidu"
            account_id = view["account_id"]
            assert view["account_summary"]["remote_user_id"] == "1516492853"
            assert view["account_summary"]["availability"] == "ready"

            # 3. Re-login with WRONG UID is rejected without overwriting original credential!
            with database.read() as conn:
                orig_acct = db.get(conn, db.accounts, account_id)
            assert orig_acct["concurrency_limit"] == 1
            orig_ref = orig_acct["credential_reference"]

            fixture.login_uid = 999999999
            fixture.login_bduss = "BDUSS_WRONG_USER"
            bad_relogin = api.post(
                "/api/v1/account-login-sessions",
                headers={"Idempotency-Key": uid()},
                json={"platform": "baidu", "account_id": account_id},
            )
            assert bad_relogin.status_code == 202, bad_relogin.text
            bad_sid = bad_relogin.json()["session_id"]
            deadline = time.monotonic() + 25
            bad_view = None
            while time.monotonic() < deadline:
                bad_view = api.get(f"/api/v1/account-login-sessions/{bad_sid}").json()
                if bad_view["outcome"] is not None:
                    break
                time.sleep(0.1)
            assert bad_view["outcome"] == "failed"
            assert bad_view["error"]["code"] == "UID_MISMATCH"
            with database.read() as conn:
                after_bad = db.get(conn, db.accounts, account_id)
            assert after_bad["credential_reference"] == orig_ref

            # Restore right UID & BDUSS
            fixture.login_uid = 1516492853
            fixture.login_bduss = "BDUSS_FIXTURE_V1"

            # 4. Preferences update + remote directory browsing
            pref_res = api.patch(
                f"/api/v1/accounts/{account_id}/preferences",
                headers={"Idempotency-Key": uid()},
                json={"default_remote_directory": "/备份/"},
            )
            assert pref_res.status_code == 200, pref_res.text
            assert pref_res.json()["preferences"]["default_remote_directory"] == "/备份"

            ls_res = api.get(
                f"/api/v1/accounts/{account_id}/remote-directories", params={"dir": "/"}
            )
            assert ls_res.status_code == 200, ls_res.text
            assert ls_res.json()["dir"] == "/"

            # 5. Submit v2 file_set work (folder + file + empty folder) and execute via shared-slot Supervisor!
            work_dir = tmp_path / "p2-upload-work"
            (work_dir / "项目A" / "空目录").mkdir(parents=True)
            (work_dir / "项目A" / "说明.txt").write_bytes(b"hello baidu p2 supervised")
            work_id = uid()
            manifest = {
                "version": 2,
                "work": {"id": work_id, "ready": True, "title": "P2真实引擎上传"},
                "assets": {"files": [{"id": "f_notes", "path": "项目A/说明.txt"}]},
                "upload_units": [
                    {
                        "id": "u_baidu",
                        "mode": "file_set",
                        "files": [{"asset": "f_notes", "relative_path": "项目A/说明.txt"}],
                        "directories": [
                            {"id": "d_a", "relative_path": "项目A"},
                            {"id": "d_empty", "relative_path": "项目A/空目录"},
                        ],
                        "targets": [
                            {
                                "platform": "baidu",
                                "account": account_id,
                                "enabled": True,
                                "options": {"remote_directory": "/备份", "conflict_policy": "fail"},
                            }
                        ],
                    }
                ],
            }
            service.registration(uid(), Registration(directory=str(work_dir), manifest=manifest))
            _, sub = service.submit(
                work_id, uid(), Submission(directory=str(work_dir), manifest=manifest)
            )
            batch_id = sub["batch_id"]

            store = ExecutionStore(database, clock=clock)
            store.register()
            supervisor = Supervisor(store)

            # Directory 1: /备份 (QUEUED) holds single account slot 0 -> no file task can claim!
            d1_att = store.claim_directory()
            assert d1_att is not None
            assert store.claim() is None
            assert store.claim_directory() is None

            # While d1 holds slot 0, account waiting_reason detects active directory lease!
            with database.read() as conn:
                from upload_platform.application.accounts import Accounts

                assert Accounts.waiting_reason(conn, account_id) is not None

            supervisor.execute_directory(d1_att)
            # /备份 SUCCEEDED -> promoted /备份/项目A to QUEUED
            d2_att = store.claim_directory()
            assert d2_att is not None
            supervisor.execute_directory(d2_att)
            # /备份/项目A SUCCEEDED -> promoted /备份/项目A/空目录 AND 说明.txt to QUEUED
            d3_att = store.claim_directory()
            assert d3_att is not None
            supervisor.execute_directory(d3_att)
            # Now claim and execute the file task 说明.txt
            t_att = store.claim()
            assert t_att is not None
            supervisor.execute(t_att)

            batch_detail = api.get(f"/api/v1/batches/{batch_id}").json()
            assert batch_detail["status"] == "SUCCEEDED"
            assert [
                (d["remote_path"], d["status"], d["result_source"])
                for d in batch_detail["directory_operations"]
            ] == [
                ("/备份", "SUCCEEDED", "created"),
                ("/备份/项目A", "SUCCEEDED", "created"),
                ("/备份/项目A/空目录", "SUCCEEDED", "created"),
            ]
            task_detail = service.task(sub["tasks"][0]["task_id"])
            assert task_detail["status"] == "SUCCEEDED"
            assert task_detail["receipt"]["fake"] is False
            assert task_detail["receipt"]["evidence"]["remote_path"] == "/备份/项目A/说明.txt"
            assert task_detail["receipt"]["evidence"]["source"] == "create"
    finally:
        database.close()
        fixture.close()


def test_p2_cancel_before_permit_cascade_blocks_lost_reply_recovery_and_relogin_waits_for_dir_slot(
    tmp_path, clock
):
    exe = _find_fixture_exe()
    if exe is None:
        pytest.skip("requires separately built baidu-upload-engine protocol-fixture executable")

    fixture = MockBaiduFixture()
    cfg = _make_baidu_config(tmp_path, exe, fixture.base_url)
    database = db.Database(cfg)
    database.initialize()
    service = Service(database, clock)
    try:
        with TestClient(
            create_app(cfg, database, service),
            base_url=cfg.api_url,
            headers={"X-Upload-Platform-Client": "cli-v1"},
        ) as api:
            # Login first
            sid = api.post(
                "/api/v1/account-login-sessions",
                headers={"Idempotency-Key": uid()},
                json={"platform": "baidu"},
            ).json()["session_id"]
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                view = api.get(f"/api/v1/account-login-sessions/{sid}").json()
                if view["outcome"] is not None:
                    break
                time.sleep(0.1)
            assert view["outcome"] == "succeeded"
            account_id = view["account_id"]

            # 1. Cancel directory before permit -> ZERO /api/create requests & cascade BLOCKED!
            work_dir = tmp_path / "cancel-cascade"
            (work_dir / "子目录").mkdir(parents=True)
            (work_dir / "子目录" / "doc.txt").write_bytes(b"abc")
            w1 = uid()
            m1 = {
                "version": 2,
                "work": {"id": w1, "ready": True, "title": "取消级联"},
                "assets": {"files": [{"id": "f1", "path": "子目录/doc.txt"}]},
                "upload_units": [
                    {
                        "id": "u1",
                        "mode": "file_set",
                        "files": [{"asset": "f1", "relative_path": "子目录/doc.txt"}],
                        "directories": [{"id": "d_sub", "relative_path": "子目录"}],
                        "targets": [
                            {
                                "platform": "baidu",
                                "account": account_id,
                                "enabled": True,
                                "options": {
                                    "remote_directory": "/取消根",
                                    "conflict_policy": "fail",
                                },
                            }
                        ],
                    }
                ],
            }
            service.registration(uid(), Registration(directory=str(work_dir), manifest=m1))
            _, sub1 = service.submit(w1, uid(), Submission(directory=str(work_dir), manifest=m1))
            root_dir_id = next(
                d["directory_operation_id"]
                for d in sub1["directory_operations"]
                if d["remote_path"] == "/取消根"
            )
            sub_dir_id = next(
                d["directory_operation_id"]
                for d in sub1["directory_operations"]
                if d["remote_path"] == "/取消根/子目录"
            )
            file_task_id = sub1["tasks"][0]["task_id"]

            store = ExecutionStore(database, clock=clock)
            store.register()
            att1 = store.claim_directory()
            assert att1 is not None and att1["operation_id"] == root_dir_id

            def cancel_after_intent(point):
                if point == "after_intent":
                    service.cancel_directory_operation(root_dir_id, uid(), Empty())

            Supervisor(store, fault=cancel_after_intent).execute_directory(att1)
            assert fixture.mkdir_calls == []  # ZERO remote mkdir calls before permit!
            assert service.directory_operation(root_dir_id)["status"] == "CANCELLED"
            assert service.directory_operation(sub_dir_id)["status"] == "BLOCKED"
            assert service.task(file_task_id)["status"] == "BLOCKED"

            # 2. Lost result.json after engine succeeded -> inspect-operation recovers SUCCEEDED with 1 mkdir!
            work_dir2 = tmp_path / "lost-reply"
            (work_dir2 / "恢复目录").mkdir(parents=True)
            w2 = uid()
            m2 = {
                "version": 2,
                "work": {"id": w2, "ready": True, "title": "失联查回"},
                "assets": {"files": []},
                "upload_units": [
                    {
                        "id": "u2",
                        "mode": "file_set",
                        "files": [],
                        "directories": [{"id": "d_rec", "relative_path": "恢复目录"}],
                        "targets": [
                            {
                                "platform": "baidu",
                                "account": account_id,
                                "enabled": True,
                                "options": {"remote_directory": "/", "conflict_policy": "fail"},
                            }
                        ],
                    }
                ],
            }
            service.registration(uid(), Registration(directory=str(work_dir2), manifest=m2))
            _, sub2 = service.submit(w2, uid(), Submission(directory=str(work_dir2), manifest=m2))
            rec_dir_id = sub2["directory_operations"][0]["directory_operation_id"]
            att2 = store.claim_directory()
            assert att2 is not None and att2["operation_id"] == rec_dir_id

            def crash_and_delete_result(point):
                if point == "after_result_before_commit":
                    cur = service.directory_operation(rec_dir_id)["attempt"]
                    Path(cur["execution"]["result_path"]).unlink(missing_ok=True)
                    raise RuntimeError("simulated worker crash before committing result")

            Supervisor(store, fault=crash_and_delete_result).execute_directory(att2)
            # Directory operation is still RUNNING (uncommitted), lease expires -> recovery takes over!
            clock.value += cfg.lease_seconds + 5
            rec_store = ExecutionStore(database, clock=clock)
            rec_store.register()
            claimed_rec = rec_store.recovery_claim_directory()
            assert claimed_rec is not None
            Supervisor(rec_store).recover_directory(claimed_rec)
            rec_detail = service.directory_operation(rec_dir_id)
            assert rec_detail["status"] == "SUCCEEDED"
            assert rec_detail["result_source"] == "created"
            assert fixture.mkdir_calls == ["/恢复目录"]  # EXACTLY ONE remote mkdir!

            # 3. Same-UID re-login waits while active DirectoryOperation holds slot 0, then rotates ref!
            work_dir3 = tmp_path / "relogin-wait"
            (work_dir3 / "占位目录").mkdir(parents=True)
            w3 = uid()
            m3 = {
                "version": 2,
                "work": {"id": w3, "ready": True, "title": "重登等待"},
                "assets": {"files": []},
                "upload_units": [
                    {
                        "id": "u3",
                        "mode": "file_set",
                        "files": [],
                        "directories": [{"id": "d_hold", "relative_path": "占位目录"}],
                        "targets": [
                            {
                                "platform": "baidu",
                                "account": account_id,
                                "enabled": True,
                                "options": {"remote_directory": "/", "conflict_policy": "fail"},
                            }
                        ],
                    }
                ],
            }
            service.registration(uid(), Registration(directory=str(work_dir3), manifest=m3))
            service.submit(w3, uid(), Submission(directory=str(work_dir3), manifest=m3))
            held_att = rec_store.claim_directory()
            assert held_att is not None

            with database.read() as conn:
                old_ref = db.get(conn, db.accounts, account_id)["credential_reference"]
            fixture.tokens["BDUSS_FIXTURE_V2"] = (1516492853, "baidu_live_tester_v2")
            fixture.login_bduss = "BDUSS_FIXTURE_V2"

            relogin_sid = api.post(
                "/api/v1/account-login-sessions",
                headers={"Idempotency-Key": uid()},
                json={"platform": "baidu", "account_id": account_id},
            ).json()["session_id"]

            # Wait briefly and verify it stays in waiting_for_executions while dir lease is held!
            time.sleep(0.5)
            waiting_view = api.get(f"/api/v1/account-login-sessions/{relogin_sid}").json()
            assert waiting_view["phase"] in ("queued", "waiting_for_executions")
            assert waiting_view["outcome"] is None

            # Finish held directory operation -> releases slot 0 -> re-login completes automatically!
            Supervisor(rec_store).execute_directory(held_att)
            deadline = time.monotonic() + 25
            done_view = None
            while time.monotonic() < deadline:
                done_view = api.get(f"/api/v1/account-login-sessions/{relogin_sid}").json()
                if done_view["outcome"] is not None:
                    break
                time.sleep(0.1)
            assert done_view["outcome"] == "succeeded", done_view
            assert done_view["account_id"] == account_id
            with database.read() as conn:
                rotated = db.get(conn, db.accounts, account_id)
            assert rotated["credential_reference"] != old_ref
            assert rotated["display_name"] == "baidu_live_tester_v2"
    finally:
        database.close()
        fixture.close()


def test_p2_negative_paths_mid_chunk_cancel_checkpoint_receipt_recovery_and_immediate_dir_cancel(
    tmp_path, clock
):
    exe = _find_fixture_exe()
    if exe is None:
        pytest.skip("requires separately built baidu-upload-engine protocol-fixture executable")

    fixture = MockBaiduFixture()
    cfg = _make_baidu_config(tmp_path, exe, fixture.base_url)
    database = db.Database(cfg)
    database.initialize()
    service = Service(database, clock)
    try:
        with TestClient(
            create_app(cfg, database, service),
            base_url=cfg.api_url,
            headers={"X-Upload-Platform-Client": "cli-v1"},
        ) as api:
            sid = api.post(
                "/api/v1/account-login-sessions",
                headers={"Idempotency-Key": uid()},
                json={"platform": "baidu"},
            ).json()["session_id"]
            deadline = time.monotonic() + 25
            view = None
            while time.monotonic() < deadline:
                view = api.get(f"/api/v1/account-login-sessions/{sid}").json()
                if view["outcome"] is not None:
                    break
                time.sleep(0.1)
            assert view is not None and view["outcome"] == "succeeded"
            account_id = view["account_id"]

            # 1. Immediate cancel of QUEUED directory cascades BLOCKED to child directory and file task!
            w_imm_dir = tmp_path / "immediate-cancel"
            (w_imm_dir / "嵌套").mkdir(parents=True)
            (w_imm_dir / "嵌套" / "item.txt").write_bytes(b"immediate")
            w_imm = uid()
            m_imm = {
                "version": 2,
                "work": {"id": w_imm, "ready": True, "title": "排队取消级联"},
                "assets": {"files": [{"id": "f_imm", "path": "嵌套/item.txt"}]},
                "upload_units": [
                    {
                        "id": "u_imm",
                        "mode": "file_set",
                        "files": [{"asset": "f_imm", "relative_path": "嵌套/item.txt"}],
                        "directories": [{"id": "d_imm", "relative_path": "嵌套"}],
                        "targets": [
                            {
                                "platform": "baidu",
                                "account": account_id,
                                "enabled": True,
                                "options": {
                                    "remote_directory": "/即时取消",
                                    "conflict_policy": "fail",
                                },
                            }
                        ],
                    }
                ],
            }
            service.registration(uid(), Registration(directory=str(w_imm_dir), manifest=m_imm))
            _, sub_imm = service.submit(
                w_imm, uid(), Submission(directory=str(w_imm_dir), manifest=m_imm)
            )
            root_imm = next(
                d["directory_operation_id"]
                for d in sub_imm["directory_operations"]
                if d["remote_path"] == "/即时取消"
            )
            child_imm = next(
                d["directory_operation_id"]
                for d in sub_imm["directory_operations"]
                if d["remote_path"] == "/即时取消/嵌套"
            )
            file_imm = sub_imm["tasks"][0]["task_id"]
            service.cancel_directory_operation(root_imm, uid(), Empty())
            assert service.directory_operation(root_imm)["status"] == "CANCELLED"
            assert service.directory_operation(child_imm)["status"] == "BLOCKED"
            assert service.task(file_imm)["status"] == "BLOCKED"

            # 2. Cancel right AFTER accepted & BEFORE permit (via monkeypatching baidu_accepted hook)
            w_acc_dir = tmp_path / "cancel-after-accept"
            (w_acc_dir / "受理后取消").mkdir(parents=True)
            w_acc = uid()
            m_acc = {
                "version": 2,
                "work": {"id": w_acc, "ready": True, "title": "受理后许可前取消"},
                "assets": {"files": []},
                "upload_units": [
                    {
                        "id": "u_acc",
                        "mode": "file_set",
                        "files": [],
                        "directories": [{"id": "d_acc", "relative_path": "受理后取消"}],
                        "targets": [
                            {
                                "platform": "baidu",
                                "account": account_id,
                                "enabled": True,
                                "options": {"remote_directory": "/", "conflict_policy": "fail"},
                            }
                        ],
                    }
                ],
            }
            service.registration(uid(), Registration(directory=str(w_acc_dir), manifest=m_acc))
            _, sub_acc = service.submit(
                w_acc, uid(), Submission(directory=str(w_acc_dir), manifest=m_acc)
            )
            acc_dir_id = sub_acc["directory_operations"][0]["directory_operation_id"]

            store = ExecutionStore(database, clock=clock)
            store.register()
            orig_accepted = store.baidu_accepted_directory

            def accepted_then_cancel(original, message):
                orig_accepted(original, message)
                service.cancel_directory_operation(acc_dir_id, uid(), Empty())

            store.baidu_accepted_directory = accepted_then_cancel
            att_acc = store.claim_directory()
            assert att_acc is not None and att_acc["operation_id"] == acc_dir_id
            Supervisor(store).execute_directory(att_acc)
            store.baidu_accepted_directory = orig_accepted
            assert fixture.mkdir_calls == []
            assert service.directory_operation(acc_dir_id)["status"] == "CANCELLED"

            # 3. Multi-chunk file upload mid-chunk cancel (after precreate_intent -> uploading_chunks resets in_finalize!)
            w_chunk_dir = tmp_path / "mid-chunk-cancel"
            w_chunk_dir.mkdir(parents=True)
            # 9 MiB -> 3 chunks (4 MiB each)
            (w_chunk_dir / "large.bin").write_bytes(b"A" * (9 * 1024 * 1024))
            w_chunk = uid()
            m_chunk = {
                "version": 2,
                "work": {"id": w_chunk, "ready": True, "title": "分片中途取消"},
                "assets": {"files": [{"id": "f_big", "path": "large.bin"}]},
                "upload_units": [
                    {
                        "id": "u_big",
                        "mode": "file_set",
                        "files": [{"asset": "f_big", "relative_path": "large.bin"}],
                        "directories": [],
                        "targets": [
                            {
                                "platform": "baidu",
                                "account": account_id,
                                "enabled": True,
                                "options": {"remote_directory": "/", "conflict_policy": "fail"},
                            }
                        ],
                    }
                ],
            }
            service.registration(uid(), Registration(directory=str(w_chunk_dir), manifest=m_chunk))
            _, sub_chunk = service.submit(
                w_chunk, uid(), Submission(directory=str(w_chunk_dir), manifest=m_chunk)
            )
            big_task_id = sub_chunk["tasks"][0]["task_id"]
            orig_baidu_event = store.baidu_event

            def cancel_on_first_chunk(original, message):
                orig_baidu_event(original, message)
                if message.phase == "uploading_chunks":
                    service.cancel(big_task_id, uid(), Empty())

            store.baidu_event = cancel_on_first_chunk
            att_big = store.claim()
            assert att_big is not None and att_big["task_id"] == big_task_id
            Supervisor(store).execute(att_big)
            store.baidu_event = orig_baidu_event
            assert fixture.create_calls == []  # Cancelled safely before /api/create!
            assert service.task(big_task_id)["status"] == "CANCELLED"

            # 4. File crash window: upload_checkpoint.receipt written, supervised_ops still running, result.json missing -> recovers SUCCEEDED!
            w_win_dir = tmp_path / "crash-window"
            w_win_dir.mkdir(parents=True)
            (w_win_dir / "tiny.txt").write_bytes(b"crash-window-receipt")
            w_win = uid()
            m_win = {
                "version": 2,
                "work": {"id": w_win, "ready": True, "title": "回执窗口恢复"},
                "assets": {"files": [{"id": "f_win", "path": "tiny.txt"}]},
                "upload_units": [
                    {
                        "id": "u_win",
                        "mode": "file_set",
                        "files": [{"asset": "f_win", "relative_path": "tiny.txt"}],
                        "directories": [],
                        "targets": [
                            {
                                "platform": "baidu",
                                "account": account_id,
                                "enabled": True,
                                "options": {"remote_directory": "/", "conflict_policy": "fail"},
                            }
                        ],
                    }
                ],
            }
            service.registration(uid(), Registration(directory=str(w_win_dir), manifest=m_win))
            _, sub_win = service.submit(
                w_win, uid(), Submission(directory=str(w_win_dir), manifest=m_win)
            )
            win_task_id = sub_win["tasks"][0]["task_id"]
            att_win = store.claim()
            assert att_win is not None and att_win["task_id"] == win_task_id

            def simulate_receipt_window_crash(point):
                if point == "after_result_before_commit":
                    cur = service.task(win_task_id)["attempt"]
                    op_id = cur["execution"]["operation_id"]
                    Path(cur["execution"]["result_path"]).unlink(missing_ok=True)
                    # Roll supervised_ops back to "running" with no receipt while leaving operations/{op_id}.json receipt intact!
                    sup_path = cfg.baidu.state_root / "supervised_ops" / f"{op_id}.json"
                    sup_doc = json.loads(sup_path.read_text(encoding="utf-8"))
                    sup_doc["state"] = "running"
                    sup_doc["receipt"] = None
                    sup_path.write_text(json.dumps(sup_doc), encoding="utf-8")
                    raise RuntimeError(
                        "simulated crash between checkpoint receipt and supervised_ops"
                    )

            Supervisor(store, fault=simulate_receipt_window_crash).execute(att_win)
            clock.value += cfg.lease_seconds + 5
            rec_store = ExecutionStore(database, clock=clock)
            rec_store.register()
            rec_att = rec_store.recovery_claim()
            assert rec_att is not None and rec_att["task_id"] == win_task_id
            Supervisor(rec_store).recover(rec_att)
            recovered_task = service.task(win_task_id)
            assert recovered_task["status"] == "SUCCEEDED"
            assert recovered_task["receipt"]["evidence"]["remote_path"] == "/tiny.txt"
            assert fixture.create_calls == ["/tiny.txt"]
    finally:
        database.close()
        fixture.close()
