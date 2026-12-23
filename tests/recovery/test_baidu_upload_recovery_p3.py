"""P3 跨仓故障恢复与远端回查矩阵：使用真实编译的 baidu-upload-engine (protocol-fixture) 验证全套上传边界与恢复决策。"""

import hashlib
from contextlib import ExitStack
from dataclasses import replace
import multiprocessing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import threading
import time
from urllib.parse import parse_qs, urlparse
import zlib

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from upload_platform.adapters.baidu.config import BaiduEngineConfig
from upload_platform.api.app import create_app
from upload_platform.application.accounts import Accounts, schedule_renewal
from upload_platform.application.contracts import (
    DirectoryResolutionRequest,
    Empty,
    Registration,
    ResolutionRequest,
    Submission,
)
from upload_platform.application.service import Service
from upload_platform.config import Config
from upload_platform.domain.core import uid
from upload_platform.execution.leases import ExecutionStore
from upload_platform.execution.runtime import Supervisor, Worker
from upload_platform.infrastructure import database as db
from helpers.engine_isolation import isolate, lock_engine_image


def _find_fixture_exe() -> Path | None:
    env_path = os.environ.get("BAIDU_FIXTURE_ENGINE_EXE")
    if not env_path:
        return None
    candidate = Path(env_path)
    return candidate if candidate.is_file() else None


def _indexed_1bit_png() -> bytes:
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


class ConfigurableMockBaidu:
    """支持可控故障注入（秒传命中、冲突竞态、成品断链、凭据失效、分片记录）的回环百度夹具。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.login_uid = 1516492853
        self.login_username = "baidu_p3_tester"
        self.login_bduss = "BDUSS_P3_V1"
        self.valid_tokens: dict[str, tuple[int, str]] = {
            "BDUSS_P3_V1": (1516492853, "baidu_p3_tester"),
        }
        self.poll_count = 0
        self.dirs: dict[str, dict] = {
            "/": {"fs_id": 0, "path": "/", "server_filename": "/", "size": 0, "isdir": 1}
        }
        self.files: dict[str, dict] = {}
        self.rapid_paths: set[str] = set()
        self.create_race_conflict_paths: set[str] = set()
        self.drop_on_precreate_paths: set[str] = set()
        self.drop_on_create_paths: set[str] = set()
        self.drop_after_persisting: bool = True
        self.fail_stat_with_500: bool = False
        self.pause_chunk_gate: tuple[str, int, threading.Event] | None = None
        self.chunk_uploads: list[tuple[str, str, int]] = []  # (path, uploadid, partseq)
        self.create_calls: list[str] = []
        self.mkdir_calls: list[str] = []
        self.precreate_calls: list[str] = []
        self.upload_seq = 1
        self.next_fs_id = 700001
        self.qr_png = _indexed_1bit_png()
        self._server = self._start()

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def close(self):
        self._server.shutdown()
        self._server.server_close()

    def _auth_ok(self, cookie_header: str) -> tuple[int, str] | None:
        return next(
            (info for tok, info in self.valid_tokens.items() if f"BDUSS={tok}" in cookie_header),
            None,
        )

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
                cookie = self.headers.get("Cookie", "")
                with fixture.lock:
                    if parsed.path == "/v2/api/getqrcode":
                        fixture.poll_count = 0
                        text = 'tangram_guid_1({"imgurl":"passport.baidu.com/v2/api/qrcode?sign=SIGN_P3&lp=pc"})'
                        self._send(
                            200,
                            text.encode("utf-8"),
                            "text/plain",
                            [("Set-Cookie", "BAIDUID=MOCK_P3; Path=/")],
                        )
                        return
                    if parsed.path == "/v2/api/qrcode":
                        self._send(200, fixture.qr_png, "image/png")
                        return
                    if parsed.path == "/channel/unicast":
                        fixture.poll_count += 1
                        cv = (
                            '{"status":1}' if fixture.poll_count == 1 else '{"status":0,"v":"V_P3"}'
                        )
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
                        matched = fixture._auth_ok(cookie)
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
                        if fixture._auth_ok(cookie) is None:
                            self._send(
                                200, json.dumps({"errno": -6, "errmsg": "auth"}).encode("utf-8")
                            )
                            return
                        if fixture.fail_stat_with_500:
                            self._send(500, b"server fault")
                            return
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
                q = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                cookie = self.headers.get("Cookie", "")
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length else b""
                with fixture.lock:
                    if fixture._auth_ok(cookie) is None:
                        if parsed.path == "/rest/2.0/pcs/superfile2":
                            self._send(
                                200,
                                json.dumps({"error_code": -6, "error_msg": "auth"}).encode("utf-8"),
                            )
                        else:
                            self._send(
                                200, json.dumps({"errno": -6, "errmsg": "auth"}).encode("utf-8")
                            )
                        return
                    if parsed.path == "/api/precreate":
                        form = {k: v[0] for k, v in parse_qs(raw.decode("utf-8")).items()}
                        path = form["path"]
                        fixture.precreate_calls.append(path)
                        if path in fixture.drop_on_precreate_paths:
                            fixture.drop_on_precreate_paths.remove(path)
                            self.close_connection = True
                            return
                        if path in fixture.files or path in fixture.dirs:
                            self._send(200, json.dumps({"errno": -8}).encode("utf-8"))
                            return
                        if path in fixture.rapid_paths:
                            fs_id = fixture.next_fs_id
                            fixture.next_fs_id += 1
                            size = int(form.get("size", "0"))
                            item = {
                                "fs_id": fs_id,
                                "path": path,
                                "server_filename": path.rsplit("/", 1)[-1],
                                "size": size,
                                "isdir": 0,
                                "md5": "rapid-md5-digest",
                            }
                            fixture.files[path] = item
                            self._send(
                                200,
                                json.dumps(
                                    {
                                        "errno": 0,
                                        "return_type": 2,
                                        "info": {
                                            "fs_id": fs_id,
                                            "path": path,
                                            "size": size,
                                            "md5": "rapid-md5-digest",
                                        },
                                    }
                                ).encode("utf-8"),
                            )
                            return
                        up_id = f"UP-P3-{fixture.upload_seq:03d}"
                        fixture.upload_seq += 1
                        self._send(
                            200,
                            json.dumps({"errno": 0, "return_type": 1, "uploadid": up_id}).encode(
                                "utf-8"
                            ),
                        )
                        return
                    if parsed.path == "/rest/2.0/pcs/superfile2":
                        gate = fixture.pause_chunk_gate
                        part_path = q.get("path", "")
                        part_seq = int(q.get("partseq", "0"))
                        if gate and gate[0] == part_path and gate[1] == part_seq:
                            gate_event = gate[2]
                        else:
                            gate_event = None
                if parsed.path == "/rest/2.0/pcs/superfile2":
                    if gate_event is not None:
                        gate_event.wait(timeout=90)
                    with fixture.lock:
                        ctype = self.headers.get("Content-Type", "")
                        boundary = ctype.split("boundary=")[-1].strip().encode("utf-8")
                        part = raw.split(b"--" + boundary)[1]
                        file_bytes = part.split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n", 1)[0]
                        md5_hex = hashlib.md5(file_bytes).hexdigest()
                        fixture.chunk_uploads.append((part_path, q.get("uploadid", ""), part_seq))
                        self._send(
                            200, json.dumps({"error_code": 0, "md5": md5_hex}).encode("utf-8")
                        )
                    return
                with fixture.lock:
                    if parsed.path == "/api/create":
                        form = {k: v[0] for k, v in parse_qs(raw.decode("utf-8")).items()}
                        path = form["path"]
                        is_dir = form.get("isdir") == "1"
                        if path in fixture.create_race_conflict_paths:
                            self._send(200, json.dumps({"errno": -8}).encode("utf-8"))
                            return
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
                            "md5": "server-md5" if not is_dir else None,
                        }
                        if path in fixture.drop_on_create_paths:
                            fixture.drop_on_create_paths.remove(path)
                            if fixture.drop_after_persisting:
                                if is_dir:
                                    fixture.dirs[path] = item
                                    fixture.mkdir_calls.append(path)
                                else:
                                    fixture.files[path] = item
                                    fixture.create_calls.append(path)
                            # 模拟发出成品请求后连接被服务端/网络直接断开，无回复
                            self.close_connection = True
                            return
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


def _make_config(tmp_path: Path, exe: Path, fixture_url: str) -> Config:
    caps_out = subprocess.check_output([str(exe), "capabilities"], text=True, encoding="utf-8")
    caps_data = json.loads(caps_out)
    caps_file = tmp_path / "baidu-caps.json"
    caps_file.write_text(json.dumps(caps_data), encoding="utf-8")
    return Config(
        tmp_path / "core-runtime",
        poll_seconds=0.05,
        baidu=BaiduEngineConfig(
            executable=exe,
            build_id=caps_data["engine_build_id"],
            state_root=tmp_path / "baidu-private",
            capabilities_file=caps_file,
            allow_test_engine=True,
            test_arguments=("--fixture-url", fixture_url),
        ),
    )


def _login_baidu(api: TestClient) -> str:
    created = api.post(
        "/api/v1/account-login-sessions",
        headers={"Idempotency-Key": uid()},
        json={"platform": "baidu"},
    )
    assert created.status_code == 202, created.text
    sid = created.json()["session_id"]
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        view = api.get(f"/api/v1/account-login-sessions/{sid}").json()
        if view["outcome"] is not None:
            assert view["outcome"] == "succeeded", view
            return view["account_id"]
        time.sleep(0.05)
    raise AssertionError("Baidu fixture QR login timed out")


def _drain_sync(store: ExecutionStore, supervisor: Supervisor, max_steps: int = 40) -> None:
    for _ in range(max_steps):
        d = store.claim_directory()
        if d is not None:
            supervisor.execute_directory(d)
            continue
        t = store.claim()
        if t is not None:
            supervisor.execute(t)
            continue
        break


@pytest.mark.parametrize("cancel", [False, True])
def test_locked_engine_releases_baidu_slot_for_next_file(tmp_path, clock, cancel):
    exe = _find_fixture_exe()
    if not exe:
        pytest.skip("requires baidu protocol fixture")
    image = shutil.copyfile(exe, tmp_path / "engine.exe")
    fixture = ConfigurableMockBaidu()
    cfg = _make_config(tmp_path, image, fixture.base_url)
    database = db.Database(cfg)
    service = Service(database, clock)
    try:
        with TestClient(
            create_app(cfg, database, service),
            base_url=cfg.api_url,
            headers={"X-Upload-Platform-Client": "cli-v1"},
        ) as api:
            account = _login_baidu(api)
        database.initialize()
        source = tmp_path / "source"
        (source / "folder").mkdir(parents=True)
        names = ["first", "second"]
        for name in names:
            (source / name).write_bytes(b"fixture")
        target = dict(
            platform="baidu",
            account=account,
            enabled=True,
            options=dict(remote_directory="/", conflict_policy="fail"),
        )
        unit = dict(
            id="u",
            mode="file_set",
            files=[dict(asset=name, relative_path=name) for name in names],
            directories=[dict(id="d", relative_path="folder")],
            targets=[target],
        )
        work = uid()
        manifest = dict(
            version=2,
            work=dict(id=work, title="shared slot"),
            assets=dict(files=[dict(id=name, path=name) for name in names]),
            upload_units=[unit],
        )
        service.registration(uid(), Registration(directory=str(source), manifest=manifest))
        service.submit(work, uid(), Submission(directory=str(source), manifest=manifest))
        store = ExecutionStore(database, clock=clock)
        store.register()

        def cancel_before_creation(point):
            if cancel and point == "after_intent":
                if "task_id" in attempt:
                    service.cancel(attempt["task_id"], uid(), Empty())
                else:
                    service.cancel_directory_operation(attempt["operation_id"], uid(), Empty())

        supervisor = Supervisor(store, fault=cancel_before_creation)
        with lock_engine_image(image):
            attempt = store.claim_directory()
            supervisor.execute_directory(attempt)
            folder = service.directory_operation(attempt["operation_id"])
            assert folder["status"] == ("CANCELLED" if cancel else "RETRY_WAIT")
            attempt = store.claim()
            supervisor.execute(attempt)
            file = service.task(attempt["task_id"])
            assert file["status"] == folder["status"] and file["receipt"] is None

        for item in (folder, file):
            saved = item["attempt"]
            assert saved["permission_at"] is None and saved["error"] == "engine_unavailable"
            assert (
                saved["exit_confirmed"]
                and saved["execution"]["exit_proof"] == "create_process_rejected"
            )
        with database.read() as conn:
            leases = db.many(conn, select(db.leases))
            assert len(leases) == 4 and all(row["released_at"] is not None for row in leases)
        assert not fixture.mkdir_calls and not fixture.create_calls
        successor = store.claim()
        Supervisor(store).execute(successor)
        done = service.task(successor["task_id"])
        assert done["status"] == "SUCCEEDED" and done["account_id"] == account
        assert fixture.create_calls == [done["snapshot"]["remote_path"]]
    finally:
        database.close()
        fixture.close()


@pytest.mark.parametrize(
    "window", ["launch", "normal", "takeover", "uncertain", "dir", "dir_takeover"]
)
def test_isolated_baidu_waits_on_original_work(tmp_path, clock, monkeypatch, window):
    from upload_platform.adapters.baidu import runtime

    exe = _find_fixture_exe()
    if not exe:
        pytest.skip("requires baidu protocol fixture")
    fixture = ConfigurableMockBaidu()
    cfg = _make_config(tmp_path, exe, fixture.base_url)
    database = db.Database(cfg)
    service = Service(database, clock)
    directory = window.startswith("dir")
    try:
        with TestClient(
            create_app(cfg, database, service),
            base_url=cfg.api_url,
            headers={"X-Upload-Platform-Client": "cli-v1"},
        ) as api:
            account = _login_baidu(api)
        database.initialize()
        isolation, image = isolate(database, tmp_path, "baidu")
        source = tmp_path / "source"
        (source / "folder").mkdir(parents=True)
        (source / "file").write_bytes(b"fixture")
        work = uid()
        unit = dict(
            id="u",
            mode="file_set",
            directories=[dict(id="d", relative_path="folder")],
            files=[dict(asset="file", relative_path="file")],
            targets=[
                dict(
                    platform="baidu",
                    account=account,
                    options=dict(remote_directory="/", conflict_policy="fail"),
                )
            ],
        )
        manifest = dict(
            version=2,
            work=dict(id=work, title="isolation"),
            assets=dict(files=[dict(id="file", path="file")]),
            upload_units=[unit],
        )
        service.registration(uid(), Registration(directory=str(source), manifest=manifest))
        _, batch = service.submit(work, uid(), Submission(directory=str(source), manifest=manifest))
        store = ExecutionStore(database, clock=clock)
        store.register()
        original = store.claim_directory() if directory else store.claim()
        read = service.directory_operation if directory else service.task
        item = original["operation_id" if directory else "task_id"]
        other = (
            batch["tasks"][0]["task_id"]
            if directory
            else batch["directory_operations"][0]["directory_operation_id"]
        )
        if window == "launch":
            with lock_engine_image(image):
                Supervisor(store).execute(original)
                assert read(item)["status"] == "RETRY_WAIT"
                assert read(item)["attempt"]["error"] == "engine_unavailable"
                assert isolation.paused() == ("baidu",)
                assert store.claim_directory() is None
                assert service.directory_operation(other)["attempt"] is None
            isolation.probe("baidu", startup=True)
            resumed = store.claim()
            assert resumed is not None and resumed["task_id"] == item
            Supervisor(store).execute(resumed)
            assert read(item)["status"] == "SUCCEEDED"
            successor = store.claim_directory()
            assert successor["operation_id"] == other
            Supervisor(store).execute_directory(successor)
            assert service.directory_operation(other)["status"] == "SUCCEEDED"
            assert fixture.mkdir_calls == ["/folder"]
            return

        if window == "uncertain":
            fixture.drop_on_create_paths.add("/file")
        original_result = runtime.read_baidu_result
        calls = []
        inspect = runtime.inspect_operation

        def counted(config, operation):
            calls.append(operation)
            return inspect(config, operation)

        # Lose only the final reply. The real engine's receipts and checkpoints remain intact.
        monkeypatch.setattr(runtime, "read_baidu_result", lambda *_: None)
        monkeypatch.setattr(runtime, "inspect_operation", counted)
        takeover = ExecutionStore(database, clock=clock)
        takeover.register()
        claim = takeover.recovery_claim_directory if directory else takeover.recovery_claim
        supervisor = Supervisor(takeover)
        recover = supervisor.recover_directory if directory else supervisor.recover
        with ExitStack() as locks:

            def interrupt(stage):
                if stage == "after_result_before_commit":
                    locks.enter_context(lock_engine_image(image))
                    if window.endswith("takeover"):
                        raise RuntimeError("lost worker after exit proof")

            first = Supervisor(store, fault=interrupt)
            (first.execute_directory if directory else first.execute)(original)
            if window.endswith("takeover"):
                clock.value += cfg.lease_seconds + 1
                recover(claim())
            waiting = read(item)
            attempt = waiting["attempt"]
            assert waiting["status"] == "RECOVERY_PENDING", waiting
            assert attempt["exit_confirmed"] and attempt["permission_at"] is not None
            assert attempt["error"] == "baidu_inspect_pending"
            operation = attempt["execution"]["operation_id"]
            assert calls == [operation] and isolation.paused() == ("baidu",)
            with database.read() as conn:
                events = list(conn.scalars(select(db.events.c.id)))
            for _ in range(3):
                clock.value += cfg.lease_seconds + 1
                assert claim() is None and store.claim() is None and store.claim_directory() is None
            assert read(item)["attempt"] == attempt and calls == [operation]
            with database.read() as conn:
                assert list(conn.scalars(select(db.events.c.id))) == events
                assert (
                    len(db.many(conn, select(db.leases).where(db.leases.c.released_at.is_(None))))
                    == 2
                )
        isolation.probe("baidu", startup=True)
        recover(claim())
        assert calls == [operation, operation]
        expected = "UNCERTAIN" if window == "uncertain" else "SUCCEEDED"
        assert read(item)["status"] == expected and read(item)["attempt"]["id"] == original["id"]
        monkeypatch.setattr(runtime, "read_baidu_result", original_result)
        _drain_sync(takeover, supervisor)
        assert fixture.mkdir_calls == ["/folder"] and len(fixture.create_calls) <= 1
        assert (service.task if directory else service.directory_operation)(other)[
            "status"
        ] == "SUCCEEDED"
        with database.read() as conn:
            assert not db.many(conn, select(db.leases).where(db.leases.c.released_at.is_(None)))
    finally:
        database.close()
        fixture.close()


def test_p3_file_modes_zero_byte_rapid_upload_conflict_fail_and_dir_reuse_vs_file_conflict(
    tmp_path, clock
):
    exe = _find_fixture_exe()
    if exe is None:
        pytest.skip("requires separately built baidu-upload-engine protocol-fixture executable")

    fixture = ConfigurableMockBaidu()
    fixture.dirs["/已有目录"] = {
        "fs_id": 600001,
        "path": "/已有目录",
        "server_filename": "已有目录",
        "size": 0,
        "isdir": 1,
    }
    fixture.files["/已有目录/已存在.txt"] = {
        "fs_id": 600002,
        "path": "/已有目录/已存在.txt",
        "server_filename": "已存在.txt",
        "size": 99,
        "isdir": 0,
        "md5": "old-md5",
    }
    fixture.files["/同名文件冲突"] = {
        "fs_id": 600003,
        "path": "/同名文件冲突",
        "server_filename": "同名文件冲突",
        "size": 12,
        "isdir": 0,
        "md5": "file-blocking-dir",
    }
    fixture.rapid_paths.add("/已有目录/rapid.bin")
    fixture.create_race_conflict_paths.add("/已有目录/race.txt")

    cfg = _make_config(tmp_path, exe, fixture.base_url)
    database = db.Database(cfg)
    database.initialize()
    service = Service(database, clock)
    try:
        with TestClient(
            create_app(cfg, database, service),
            base_url=cfg.api_url,
            headers={"X-Upload-Platform-Client": "cli-v1"},
        ) as api:
            account_id = _login_baidu(api)

            # Batch 1: existing dir reuse + 0-byte file + rapid upload + existing file conflict + create errno=-8 race
            w1_dir = tmp_path / "batch1"
            w1_dir.mkdir(parents=True)
            (w1_dir / "empty.txt").write_bytes(b"")
            (w1_dir / "rapid.bin").write_bytes(b"rapid-content-123456")
            (w1_dir / "已存在.txt").write_bytes(b"new-version-must-fail")
            (w1_dir / "race.txt").write_bytes(b"race-content")
            w1 = uid()
            m1 = {
                "version": 2,
                "work": {"id": w1, "ready": True, "title": "P3边界矩阵"},
                "assets": {
                    "files": [
                        {"id": "f_empty", "path": "empty.txt"},
                        {"id": "f_rapid", "path": "rapid.bin"},
                        {"id": "f_conflict", "path": "已存在.txt"},
                        {"id": "f_race", "path": "race.txt"},
                    ]
                },
                "upload_units": [
                    {
                        "id": "u1",
                        "mode": "file_set",
                        "files": [
                            {"asset": "f_empty", "relative_path": "empty.txt"},
                            {"asset": "f_rapid", "relative_path": "rapid.bin"},
                            {"asset": "f_conflict", "relative_path": "已存在.txt"},
                            {"asset": "f_race", "relative_path": "race.txt"},
                        ],
                        "directories": [],
                        "targets": [
                            {
                                "platform": "baidu",
                                "account": account_id,
                                "enabled": True,
                                "options": {
                                    "remote_directory": "/已有目录",
                                    "conflict_policy": "fail",
                                },
                            }
                        ],
                    }
                ],
            }
            service.registration(uid(), Registration(directory=str(w1_dir), manifest=m1))
            _, sub1 = service.submit(w1, uid(), Submission(directory=str(w1_dir), manifest=m1))

            store = ExecutionStore(database, clock=clock)
            store.register()
            _drain_sync(store, Supervisor(store))

            batch1 = api.get(f"/api/v1/batches/{sub1['batch_id']}").json()
            assert batch1["status"] == "PARTIAL_SUCCESS"
            assert len(batch1["directory_operations"]) == 1
            d_existing = batch1["directory_operations"][0]
            assert d_existing["status"] == "SUCCEEDED"
            assert d_existing["result_source"] == "already_exists_dir"
            assert d_existing["remote_fs_id"] == "600001"

            tasks_by_key = {
                t["snapshot"]["item_key"]: service.task(t["id"]) for t in batch1["tasks"]
            }
            # 0-byte file uploads 1 empty-MD5 block and creates size=0 receipt
            assert tasks_by_key["f_empty"]["status"] == "SUCCEEDED"
            assert tasks_by_key["f_empty"]["receipt"]["evidence"]["size"] == 0
            assert tasks_by_key["f_empty"]["receipt"]["evidence"]["source"] == "create"
            # Rapid upload (precreate return_type=2) skipped chunks & /api/create
            assert tasks_by_key["f_rapid"]["status"] == "SUCCEEDED"
            assert tasks_by_key["f_rapid"]["receipt"]["evidence"]["source"] == "precreate_rapid"
            assert "/已有目录/rapid.bin" not in fixture.create_calls
            assert all(p != "/已有目录/rapid.bin" for p, _, _ in fixture.chunk_uploads)
            # Existing file conflict fail -> FAILED permanent, old remote file untouched!
            assert tasks_by_key["f_conflict"]["status"] == "FAILED"
            assert tasks_by_key["f_conflict"]["attempt"]["error"] == "CONFLICT_FAIL"
            assert fixture.files["/已有目录/已存在.txt"]["fs_id"] == 600002
            # /api/create errno=-8 race -> FAILED permanent CONFLICT_FAIL
            assert tasks_by_key["f_race"]["status"] == "FAILED"
            assert tasks_by_key["f_race"]["attempt"]["error"] == "CONFLICT_FAIL"

            # Batch 2: directory path collides with existing remote FILE -> dir FAILED, child task BLOCKED!
            w2_dir = tmp_path / "batch2"
            w2_dir.mkdir(parents=True)
            (w2_dir / "child.txt").write_bytes(b"child")
            w2 = uid()
            m2 = {
                "version": 2,
                "work": {"id": w2, "ready": True, "title": "目录同名普通文件冲突"},
                "assets": {"files": [{"id": "f_child", "path": "child.txt"}]},
                "upload_units": [
                    {
                        "id": "u2",
                        "mode": "file_set",
                        "files": [{"asset": "f_child", "relative_path": "child.txt"}],
                        "directories": [],
                        "targets": [
                            {
                                "platform": "baidu",
                                "account": account_id,
                                "enabled": True,
                                "options": {
                                    "remote_directory": "/同名文件冲突",
                                    "conflict_policy": "fail",
                                },
                            }
                        ],
                    }
                ],
            }
            service.registration(uid(), Registration(directory=str(w2_dir), manifest=m2))
            _, sub2 = service.submit(w2, uid(), Submission(directory=str(w2_dir), manifest=m2))
            _drain_sync(store, Supervisor(store))

            d_conflict = service.directory_operation(
                sub2["directory_operations"][0]["directory_operation_id"]
            )
            assert d_conflict["status"] == "FAILED"
            assert d_conflict["attempt"]["error"] == "CONFLICT_EXISTING_FILE"
            child_task = service.task(sub2["tasks"][0]["task_id"])
            assert child_task["status"] == "BLOCKED"
            assert child_task["snapshot"]["blocked_reason"] == "parent_directory_failed"
    finally:
        database.close()
        fixture.close()


def test_p3_real_process_kill_mid_chunk_cross_process_resume_and_same_size_tamper(tmp_path, clock):
    exe = _find_fixture_exe()
    if exe is None:
        pytest.skip("requires separately built baidu-upload-engine protocol-fixture executable")

    import win32api
    import win32process

    fixture = ConfigurableMockBaidu()
    cfg = _make_config(tmp_path, exe, fixture.base_url)
    database = db.Database(cfg)
    database.initialize()
    service = Service(database, clock)
    try:
        with TestClient(
            create_app(cfg, database, service),
            base_url=cfg.api_url,
            headers={"X-Upload-Platform-Client": "cli-v1"},
        ) as api:
            account_id = _login_baidu(api)

            # 1. Real hard-kill after chunk 0 -> Core recovery -> Attempt 2 resumes same upload_id skipping chunk 0!
            work_dir = tmp_path / "resume-work"
            work_dir.mkdir(parents=True)
            big_file = work_dir / "video9m.bin"
            # 9 MiB = 3 chunks (4 MiB + 4 MiB + 1 MiB)
            big_file.write_bytes(
                b"X" * (4 * 1024 * 1024) + b"Y" * (4 * 1024 * 1024) + b"Z" * (1024 * 1024)
            )
            w1 = uid()
            m1 = {
                "version": 2,
                "work": {"id": w1, "ready": True, "title": "强杀跨进程续传"},
                "assets": {"files": [{"id": "f_resume", "path": "video9m.bin"}]},
                "upload_units": [
                    {
                        "id": "u_resume",
                        "mode": "file_set",
                        "files": [{"asset": "f_resume", "relative_path": "video9m.bin"}],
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
            service.registration(uid(), Registration(directory=str(work_dir), manifest=m1))
            _, sub1 = service.submit(w1, uid(), Submission(directory=str(work_dir), manifest=m1))
            task_id = sub1["tasks"][0]["task_id"]

            isolation, image = isolate(database, tmp_path, "baidu")
            store = ExecutionStore(database, clock=clock)
            store.register()
            orig_event = store.baidu_event
            killed = {"done": False}
            gate1 = threading.Event()
            fixture.pause_chunk_gate = ("/video9m.bin", 1, gate1)

            def hard_kill_after_chunk_0(original, message):
                orig_event(original, message)
                if (
                    not killed["done"]
                    and message.phase == "uploading_chunks"
                    and (message.details or {}).get("completed_chunks", 0) >= 1
                ):
                    killed["done"] = True
                    cur_att = service.task(task_id)["attempt"]
                    pid = cur_att["execution"]["pid"]
                    handle = win32api.OpenProcess(0x0001, False, pid)
                    try:
                        win32process.TerminateProcess(handle, 99)
                    finally:
                        handle.Close()
                    gate1.set()

            store.baidu_event = hard_kill_after_chunk_0
            att1 = store.claim()
            assert att1 is not None
            with ExitStack() as locks:

                def lock_inspection(point):
                    if point == "after_result_before_commit":
                        locks.enter_context(lock_engine_image(image))

                Supervisor(store, fault=lock_inspection).execute(att1)
            store.baidu_event = orig_event
            fixture.pause_chunk_gate = None
            gate1.set()

            assert killed["done"] is True
            pending = service.task(task_id)
            assert pending["status"] == "RECOVERY_PENDING"
            assert pending["attempt"]["error"] == "baidu_inspect_pending"
            clock.value += cfg.lease_seconds + 1
            assert store.recovery_claim() is None
            isolation.probe("baidu", startup=True)
            Supervisor(store).recover(store.recovery_claim())
            mid_state = service.task(task_id)
            assert mid_state["status"] == "RETRY_WAIT"
            assert mid_state["attempt"]["error"] == "interrupted_during_chunks"

            # Advance clock past retry delay and run Attempt 2 -> reuses exact upload_id!
            clock.value += 120
            att2 = store.claim()
            assert att2 is not None and att2["attempt_number"] == 2
            Supervisor(store).execute(att2)

            done_task = service.task(task_id)
            assert done_task["status"] == "SUCCEEDED"
            rc = done_task["receipt"]["evidence"]
            assert rc["resumed_chunks"] >= 1
            assert rc["uploaded_chunks"] <= 2
            # Only ONE precreate call and ONE upload_id across both processes!
            video_uploads = [u for u in fixture.chunk_uploads if u[0] == "/video9m.bin"]
            assert len({up_id for _, up_id, _ in video_uploads}) == 1
            assert fixture.precreate_calls.count("/video9m.bin") == 1
            assert fixture.create_calls.count("/video9m.bin") == 1

            # 2. Same-size source tamper between kill and resume -> permanent SOURCE_CHANGED without reusing upload_id!
            tamper_file = work_dir / "tamper9m.bin"
            tamper_file.write_bytes(
                b"A" * (4 * 1024 * 1024) + b"B" * (4 * 1024 * 1024) + b"C" * (1024 * 1024)
            )
            w2 = uid()
            m2 = {
                "version": 2,
                "work": {"id": w2, "ready": True, "title": "同大小篡改拦截"},
                "assets": {"files": [{"id": "f_tamper", "path": "tamper9m.bin"}]},
                "upload_units": [
                    {
                        "id": "u_tamper",
                        "mode": "file_set",
                        "files": [{"asset": "f_tamper", "relative_path": "tamper9m.bin"}],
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
            service.registration(uid(), Registration(directory=str(work_dir), manifest=m2))
            _, sub2 = service.submit(w2, uid(), Submission(directory=str(work_dir), manifest=m2))
            tamper_task_id = sub2["tasks"][0]["task_id"]

            killed2 = {"done": False}
            gate2 = threading.Event()
            fixture.pause_chunk_gate = ("/tamper9m.bin", 1, gate2)

            def hard_kill_tamper(original, message):
                orig_event(original, message)
                if (
                    not killed2["done"]
                    and message.phase == "uploading_chunks"
                    and (message.details or {}).get("completed_chunks", 0) >= 1
                ):
                    killed2["done"] = True
                    cur_att = service.task(tamper_task_id)["attempt"]
                    handle = win32api.OpenProcess(0x0001, False, cur_att["execution"]["pid"])
                    try:
                        win32process.TerminateProcess(handle, 99)
                    finally:
                        handle.Close()
                    gate2.set()

            store.baidu_event = hard_kill_tamper
            att_t1 = store.claim()
            Supervisor(store).execute(att_t1)
            store.baidu_event = orig_event
            fixture.pause_chunk_gate = None
            gate2.set()
            assert service.task(tamper_task_id)["status"] == "RETRY_WAIT"

            # Overwrite with DIFFERENT content of the EXACT SAME byte size (9 MiB)!
            tamper_file.write_bytes(
                b"D" * (4 * 1024 * 1024) + b"E" * (4 * 1024 * 1024) + b"F" * (1024 * 1024)
            )
            clock.value += 120
            att_t2 = store.claim()
            assert att_t2 is not None
            Supervisor(store).execute(att_t2)

            tamper_done = service.task(tamper_task_id)
            assert tamper_done["status"] == "FAILED"
            assert tamper_done["attempt"]["error"] == "SOURCE_CHANGED"
            assert "/tamper9m.bin" not in fixture.create_calls
    finally:
        database.close()
        fixture.close()


def test_p3_finalize_drop_uncertain_readonly_remote_query_immutability_and_manual_resolve(
    tmp_path, clock
):
    exe = _find_fixture_exe()
    if exe is None:
        pytest.skip("requires separately built baidu-upload-engine protocol-fixture executable")

    fixture = ConfigurableMockBaidu()
    fixture.drop_on_precreate_paths.add("/precreate-drop.txt")
    fixture.drop_on_create_paths.add("/lost-file.txt")
    fixture.drop_on_create_paths.add("/失联目录")

    cfg = _make_config(tmp_path, exe, fixture.base_url)
    database = db.Database(cfg)
    database.initialize()
    service = Service(database, clock)
    try:
        with TestClient(
            create_app(cfg, database, service),
            base_url=cfg.api_url,
            headers={"X-Upload-Platform-Client": "cli-v1"},
        ) as api:
            account_id = _login_baidu(api)
            work_dir = tmp_path / "uncertain-work"
            (work_dir / "失联目录").mkdir(parents=True)
            (work_dir / "正常目录").mkdir(parents=True)
            (work_dir / "precreate-drop.txt").write_bytes(b"drop-on-precreate")
            (work_dir / "lost-file.txt").write_bytes(b"drop-on-create-payload")
            (work_dir / "normal.txt").write_bytes(b"normal-payload")

            w = uid()
            m = {
                "version": 2,
                "work": {"id": w, "ready": True, "title": "失联核查与不可篡改回执"},
                "assets": {
                    "files": [
                        {"id": "f_pre", "path": "precreate-drop.txt"},
                        {"id": "f_lost", "path": "lost-file.txt"},
                        {"id": "f_normal", "path": "normal.txt"},
                    ]
                },
                "upload_units": [
                    {
                        "id": "u_unc",
                        "mode": "file_set",
                        "files": [
                            {"asset": "f_pre", "relative_path": "precreate-drop.txt"},
                            {"asset": "f_lost", "relative_path": "lost-file.txt"},
                            {"asset": "f_normal", "relative_path": "normal.txt"},
                        ],
                        "directories": [
                            {"id": "d_lost", "relative_path": "失联目录"},
                            {"id": "d_ok", "relative_path": "正常目录"},
                        ],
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
            service.registration(uid(), Registration(directory=str(work_dir), manifest=m))
            _, sub = service.submit(w, uid(), Submission(directory=str(work_dir), manifest=m))
            tasks_by_key = {
                service.task(t["task_id"])["snapshot"]["item_key"]: t["task_id"]
                for t in sub["tasks"]
            }
            pre_task_id = tasks_by_key["f_pre"]
            lost_task_id = tasks_by_key["f_lost"]
            normal_task_id = tasks_by_key["f_normal"]
            dirs_by_path = {
                d["remote_path"]: d["directory_operation_id"] for d in sub["directory_operations"]
            }
            lost_dir_id = dirs_by_path["/失联目录"]
            ok_dir_id = dirs_by_path["/正常目录"]

            store = ExecutionStore(database, clock=clock)
            store.register()
            _drain_sync(store, Supervisor(store))

            # 0. precreate drop -> UNCERTAIN, query returns exists=False -> stays UNCERTAIN with ZERO auto-retry!
            pre_task = api.get(f"/api/v1/tasks/{pre_task_id}").json()
            assert pre_task["status"] == "UNCERTAIN"
            q_pre = api.post(
                f"/api/v1/tasks/{pre_task_id}/query",
                headers={"Idempotency-Key": uid()},
                json={},
            )
            assert q_pre.status_code == 200, q_pre.text
            assert q_pre.json()["result"]["exists"] is False
            assert service.task(pre_task_id)["status"] == "UNCERTAIN"
            clock.value += 3600
            assert store.claim() is None

            # 1. File /api/create drop -> UNCERTAIN, ZERO automatic retry + idempotent query replay!
            lost_task = api.get(f"/api/v1/tasks/{lost_task_id}").json()
            assert lost_task["status"] == "UNCERTAIN"
            assert lost_task["available_actions"]["query"]["allowed"] is True

            # Read-only query observes candidate remote object, NEVER auto-promotes UNCERTAIN!
            q1_key = uid()
            q1 = api.post(
                f"/api/v1/tasks/{lost_task_id}/query",
                headers={"Idempotency-Key": q1_key},
                json={},
            )
            assert q1.status_code == 200, q1.text
            q1_body = q1.json()
            assert q1_body["status"] == "FINISHED"
            assert q1_body["result"]["exists"] is True
            assert q1_body["result"]["path"] == "/lost-file.txt"
            assert service.task(lost_task_id)["status"] == "UNCERTAIN"
            # Idempotent replay returns exact same query record
            q1_replay = api.post(
                f"/api/v1/tasks/{lost_task_id}/query",
                headers={"Idempotency-Key": q1_key},
                json={},
            )
            assert q1_replay.status_code == 200 and q1_replay.json()["id"] == q1_body["id"]

            # Explicit manual resolution records manual receipt and transitions to SUCCEEDED
            res_t = api.post(
                f"/api/v1/tasks/{lost_task_id}/resolve",
                headers={"Idempotency-Key": uid()},
                json=ResolutionRequest(
                    expected_task_version=lost_task["version"],
                    conclusion="succeeded",
                    reason="已通过远端只读观察核实目标文件存在",
                    evidence_refs=[f"baidu-query://{q1_body['id']}"],
                ).model_dump(),
            )
            assert res_t.status_code == 200, res_t.text
            assert service.task(lost_task_id)["status"] == "SUCCEEDED"

            # 2. Normal succeeded file later deleted remotely -> read-only query records exists=False WITHOUT mutating historical receipt.evidence!
            orig_normal = service.task(normal_task_id)
            assert orig_normal["status"] == "SUCCEEDED"
            orig_evidence = dict(orig_normal["receipt"]["evidence"])
            fixture.files.pop("/normal.txt")

            q2 = api.post(
                f"/api/v1/tasks/{normal_task_id}/query",
                headers={"Idempotency-Key": uid()},
                json={},
            )
            assert q2.status_code == 200, q2.text
            assert q2.json()["result"]["exists"] is False
            after_q2 = service.task(normal_task_id)
            assert after_q2["receipt"]["evidence"] == orig_evidence  # historical receipt immutable!
            assert after_q2["receipt"]["review_status"]["exists"] is False
            saved_last_query_at = after_q2["receipt"]["last_query_at"]
            assert saved_last_query_at is not None

            # Subsequent query failure preserves prior reliable observation & last_query_at!
            fixture.fail_stat_with_500 = True
            q3 = api.post(
                f"/api/v1/tasks/{normal_task_id}/query",
                headers={"Idempotency-Key": uid()},
                json={},
            )
            assert q3.status_code == 200, q3.text
            assert q3.json()["error"] == "query_failed"
            after_q3 = service.task(normal_task_id)
            assert after_q3["receipt"]["review_status"]["exists"] is False
            assert after_q3["receipt"]["last_query_at"] == saved_last_query_at
            assert after_q3["receipt"]["query_error"] == "query_failed"
            fixture.fail_stat_with_500 = False

            # 3. Dashboard same-origin + CSRF directory remote query + secret redaction + deleted dir immutability!
            dash_headers_read = {"Sec-Fetch-Site": "same-origin"}
            csrf_token = api.get("/api/v1/dashboard/session", headers=dash_headers_read).json()[
                "csrf_token"
            ]
            dash_headers_write = {
                "Sec-Fetch-Site": "same-origin",
                "Origin": cfg.api_url.rstrip("/"),
                "X-Upload-Platform-CSRF": csrf_token,
            }

            orig_ok_dir = service.directory_operation(ok_dir_id)
            assert orig_ok_dir["status"] == "SUCCEEDED"
            assert orig_ok_dir["result_source"] == "created"
            orig_dir_evidence = dict(orig_ok_dir["evidence"])
            fixture.dirs.pop("/正常目录")

            dq_del = api.post(
                f"/api/v1/directory-operations/{ok_dir_id}/query",
                headers={**dash_headers_write, "Idempotency-Key": uid()},
                json={},
            )
            assert dq_del.status_code == 200, dq_del.text
            raw_dash_text = dq_del.text
            assert "credential_reference" not in raw_dash_text
            assert "state_root" not in raw_dash_text
            assert dq_del.json()["result"]["exists"] is False
            ok_dir_after = service.directory_operation(ok_dir_id)
            assert ok_dir_after["evidence"] == orig_dir_evidence
            assert ok_dir_after["result_source"] == "created"
            assert ok_dir_after["last_observation"]["exists"] is False
            saved_dir_obs = dict(ok_dir_after["last_observation"])

            # Failed dir query preserves prior last_observation!
            fixture.fail_stat_with_500 = True
            dq_fail = api.post(
                f"/api/v1/directory-operations/{ok_dir_id}/query",
                headers={**dash_headers_write, "Idempotency-Key": uid()},
                json={},
            )
            assert dq_fail.status_code == 200 and dq_fail.json()["error"] == "query_failed"
            assert service.directory_operation(ok_dir_id)["last_observation"] == saved_dir_obs
            fixture.fail_stat_with_500 = False

            # Dashboard GET /directory-operations/{id}/queries works and strips secrets
            dash_qlist = api.get(
                f"/api/v1/directory-operations/{ok_dir_id}/queries", headers=dash_headers_read
            )
            assert dash_qlist.status_code == 200
            assert "state_root" not in dash_qlist.text
            assert "credential_reference" not in dash_qlist.text
            assert len(dash_qlist.json()["items"]) == 2

            # 4. Directory /api/create drop -> UNCERTAIN -> POST /directory-operations/{id}/query -> manual resolve!
            lost_dir = api.get(f"/api/v1/directory-operations/{lost_dir_id}").json()
            assert lost_dir["status"] == "UNCERTAIN"
            assert lost_dir["available_actions"]["query"]["allowed"] is True

            dq1 = api.post(
                f"/api/v1/directory-operations/{lost_dir_id}/query",
                headers={"Idempotency-Key": uid()},
                json={},
            )
            assert dq1.status_code == 200, dq1.text
            assert dq1.json()["result"]["exists"] is True
            assert dq1.json()["result"]["is_dir"] is True
            dir_after_q = api.get(f"/api/v1/directory-operations/{lost_dir_id}").json()
            assert dir_after_q["status"] == "UNCERTAIN"
            assert dir_after_q["last_observation"]["exists"] is True
            assert dir_after_q["last_observation"]["is_dir"] is True

            res_d = api.post(
                f"/api/v1/directory-operations/{lost_dir_id}/resolve",
                headers={"Idempotency-Key": uid()},
                json=DirectoryResolutionRequest(
                    expected_version=lost_dir["version"],
                    conclusion="succeeded",
                    reason="已核实远端目录存在且类型为目录",
                    evidence_refs=[f"baidu-query://{dq1.json()['id']}"],
                ).model_dump(),
            )
            assert res_d.status_code == 200, res_d.text
            assert service.directory_operation(lost_dir_id)["status"] == "SUCCEEDED"
            assert service.directory_operation(lost_dir_id)["result_source"] == "manual"

            # 5. Remote query crash after exit_confirmed -> recover_exited() completes it cleanly!
            from upload_platform.application.remote_queries import RemoteQueries

            def crash_after_exit(point):
                if point == "query_exit_confirmed":
                    raise RuntimeError("simulated crash after query exit confirmed")

            faulty_service = Service(database, clock, fault=crash_after_exit)
            with pytest.raises(RuntimeError):
                RemoteQueries(faulty_service).query(normal_task_id, uid())
            RemoteQueries(service).recover_exited()
            with database.read() as conn:
                pending_q = db.many(
                    conn,
                    select(db.remote_queries).where(db.remote_queries.c.status != "FINISHED"),
                )
            assert pending_q == []

            # 6. Remote query hitting CREDENTIAL_INVALID -> blocks account & disables query action (NO renew row)!
            with fixture.lock:
                fixture.valid_tokens.clear()
            q_cred = api.post(
                f"/api/v1/tasks/{normal_task_id}/query",
                headers={"Idempotency-Key": uid()},
                json={},
            )
            assert q_cred.status_code == 200 and q_cred.json()["error"] == "CREDENTIAL_INVALID"
            task_blocked_view = api.get(f"/api/v1/tasks/{normal_task_id}").json()
            assert task_blocked_view["available_actions"]["query"]["allowed"] is False
            with database.read() as conn:
                cred_blocks = db.many(
                    conn,
                    select(db.account_blocks).where(
                        db.account_blocks.c.account_id == account_id,
                        db.account_blocks.c.reason == "credential_invalid",
                    ),
                )
                renew_rows = db.many(
                    conn,
                    select(db.account_maintenance).where(
                        db.account_maintenance.c.account_id == account_id,
                        db.account_maintenance.c.kind == "renew",
                    ),
                )
            assert len(cred_blocks) == 1
            assert renew_rows == []
    finally:
        database.close()
        fixture.close()


def _worker_process(cfg, stop):
    database = db.Database(cfg)
    try:
        Worker(database, stop=stop).run()
    finally:
        database.close()


@pytest.mark.parametrize("interruption", ["tree", "worker", "running"])
def test_worker_loss_with_default_leases(tmp_path, interruption):
    exe = _find_fixture_exe()
    if not exe:
        pytest.skip("requires baidu protocol fixture")
    fixture = ConfigurableMockBaidu()
    cfg = replace(_make_config(tmp_path, exe, fixture.base_url), poll_seconds=0.25)
    database = db.Database(cfg)
    service = Service(database)
    ctx = multiprocessing.get_context("spawn")
    gate = threading.Event()
    processes = []

    def launch():
        # A terminated process can strand waiters on a shared multiprocessing.Event.
        stop = ctx.Event()
        proc = ctx.Process(target=_worker_process, args=(cfg, stop))
        proc.start()
        processes.append((proc, stop))
        return proc

    try:
        with TestClient(
            create_app(cfg, database, service),
            base_url=cfg.api_url,
            headers={"X-Upload-Platform-Client": "cli-v1"},
        ) as api:
            account_id = _login_baidu(api)
            directory = tmp_path / "input"
            directory.mkdir()
            (directory / "large.bin").write_bytes(b"x" * (9 * 1024 * 1024))
            (directory / "next.bin").write_bytes(b"small")
            target = dict(
                platform="baidu",
                account=account_id,
                enabled=True,
                options=dict(remote_directory="/", conflict_policy="fail"),
            )

            def submit(name):
                work_id = uid()
                manifest = dict(
                    version=2,
                    work=dict(id=work_id, title="resume"),
                    assets=dict(files=[dict(id="f", path=name)]),
                    upload_units=[
                        dict(
                            id="u",
                            mode="file_set",
                            files=[dict(asset="f", relative_path=name)],
                            targets=[target],
                        )
                    ],
                )
                service.registration(
                    uid(), Registration(directory=str(directory), manifest=manifest)
                )
                return service.submit(
                    work_id, uid(), Submission(directory=str(directory), manifest=manifest)
                )[1]["tasks"][0]["task_id"]

            fixture.pause_chunk_gate = ("/large.bin", 1, gate)
            task = submit("large.bin")
            worker = launch()
            deadline = time.monotonic() + 55
            while time.monotonic() < deadline:
                attempt = service.task(task)["attempt"]
                if attempt and attempt["phase"] == "uploading_chunks" and fixture.chunk_uploads:
                    break
                time.sleep(0.05)
            assert worker.is_alive() and fixture.chunk_uploads
            if interruption == "tree":
                subprocess.run(
                    ["taskkill", "/PID", str(worker.pid), "/T", "/F"],
                    check=True,
                    stdout=subprocess.DEVNULL,
                )
            else:
                worker.kill()
            worker.join(10)
            assert not worker.is_alive()
            if interruption != "running":
                gate.set()
            launch()
            following = submit("next.bin")
            if interruption == "running":
                from upload_platform.infrastructure.windows import stop_verified

                assert stop_verified(attempt["execution"], timeout=0.1, terminate=False) == (
                    False,
                    "exit_unconfirmed",
                )
                deadline = time.monotonic() + 65
                while time.monotonic() < deadline:
                    with database.read() as conn:
                        old = db.get(conn, db.attempts, attempt["id"])
                    if old["exit_confirmed"]:
                        break
                    time.sleep(0.25)
                assert old["exit_confirmed"] and old["recovery_generation"] == 1
                gate.set()
            deadline = time.monotonic() + 130
            while time.monotonic() < deadline:
                current = service.task(task)
                if (
                    current["status"] == "SUCCEEDED"
                    and service.task(following)["status"] == "SUCCEEDED"
                ):
                    break
                time.sleep(0.25)
            with database.read() as conn:
                old = db.get(conn, db.attempts, attempt["id"])
                assert (
                    old["exit_confirmed"]
                    and old["execution"]["exit_proof"] == "job_empty_and_host_exited"
                ), old["error"]
                assert not conn.scalar(
                    select(db.leases.c.id).where(
                        db.leases.c.attempt_id == old["id"], db.leases.c.released_at.is_(None)
                    )
                )
                assert (
                    len(db.many(conn, select(db.receipts).where(db.receipts.c.task_id == task)))
                    == 1
                )
            assert (
                current["status"] == "SUCCEEDED"
                and service.task(following)["status"] == "SUCCEEDED"
            )
            assert (
                current["attempt"]["execution"]["operation_id"] == old["execution"]["operation_id"]
            )
            if interruption == "worker":
                assert old["status"] == "SUCCEEDED" and current["attempt"]["id"] == old["id"]
            else:
                assert current["receipt"]["evidence"]["resumed_chunks"] >= 1
                assert current["receipt"]["evidence"]["uploaded_chunks"] <= 2
            assert (
                fixture.precreate_calls.count("/large.bin")
                == fixture.create_calls.count("/large.bin")
                == 1
            )
    finally:
        gate.set()
        for proc, stop in processes:
            if proc.is_alive():
                stop.set()
            proc.join(15)
            if proc.is_alive():
                proc.terminate()
                proc.join(10)
        database.close()
        fixture.close()


@pytest.mark.parametrize("window", ["retained", "saved", "lost", "offline"])
def test_directory_exit_proof_and_api_restart(tmp_path, clock, window):
    from upload_platform.execution.job_observer import JobObserver
    from upload_platform.infrastructure.windows import stop_verified

    exe = _find_fixture_exe()
    if not exe:
        pytest.skip("requires baidu protocol fixture")
    fixture = ConfigurableMockBaidu()
    cfg = replace(_make_config(tmp_path, exe, fixture.base_url), poll_seconds=0.25)
    database = db.Database(cfg)
    service = Service(database, clock)
    observer = JobObserver(database)
    try:
        with TestClient(
            create_app(cfg, database, service),
            base_url=cfg.api_url,
            headers={"X-Upload-Platform-Client": "cli-v1"},
        ) as api:
            account_id = _login_baidu(api)
        database.initialize()
        directory = tmp_path / "source"
        (directory / "folder").mkdir(parents=True)
        work_id = uid()
        manifest = dict(
            version=2,
            work=dict(id=work_id, title="directory"),
            assets=dict(files=[]),
            upload_units=[
                dict(
                    id="u",
                    mode="file_set",
                    files=[],
                    directories=[dict(id="d", relative_path="folder")],
                    targets=[
                        dict(
                            platform="baidu",
                            account=account_id,
                            enabled=True,
                            options=dict(remote_directory="/", conflict_policy="fail"),
                        )
                    ],
                )
            ],
        )
        service.registration(uid(), Registration(directory=str(directory), manifest=manifest))
        service.submit(work_id, uid(), Submission(directory=str(directory), manifest=manifest))
        store = ExecutionStore(database, clock=clock)
        store.register()
        if window != "offline":
            observer.start()
        original = store.claim_directory()
        point = "after_result_before_commit" if window == "saved" else "before_tree_verification"

        def interrupt(stage):
            if stage == point and window != "offline":
                raise RuntimeError("simulated interruption")

        Supervisor(store, fault=interrupt).execute_directory(original)
        entry = service.directory_operation(original["operation_id"])
        assert fixture.mkdir_calls == ["/folder"]
        if window == "offline":
            assert entry["status"] == "SUCCEEDED"
            return
        assert entry["attempt"]["exit_confirmed"] == (window == "saved")
        if window != "saved":
            assert original["id"] in observer.handles
            assert stop_verified(entry["attempt"]["execution"], terminate=False)[0]
        if window != "retained":
            observer.close()
            observer = JobObserver(database)
            observer.start()
        clock.value += cfg.lease_seconds + 1
        takeover = ExecutionStore(database, clock=clock)
        takeover.register()
        Supervisor(takeover).recover_directory(takeover.recovery_claim_directory())
        entry = service.directory_operation(original["operation_id"])
        assert fixture.mkdir_calls == ["/folder"]
        if window == "lost":
            assert entry["status"] == "RECOVERY_PENDING"
            assert entry["attempt"]["error"] == "job_exit_unconfirmed"
            clock.value += cfg.lease_seconds + 1
            Supervisor(takeover).recover_directory(takeover.recovery_claim_directory())
            clock.value += cfg.lease_seconds + 1
            assert takeover.recovery_claim_directory() is None
            with database.read() as conn:
                assert (
                    len(
                        conn.scalars(
                            select(db.leases.c.id).where(
                                db.leases.c.directory_attempt_id == original["id"],
                                db.leases.c.released_at.is_(None),
                            )
                        ).all()
                    )
                    == 2
                )
        else:
            assert entry["status"] == "SUCCEEDED" and entry["attempt"]["exit_confirmed"]
    finally:
        observer.close()
        assert not observer.handles
        database.close()
        fixture.close()


def test_baidu_invalid_code_without_failed_outcome_is_not_definitive(tmp_path, service):
    path = tmp_path / "result.json"
    result = {
        "protocol_version": 1,
        "engine_build_id": "fixture",
        "operation_id": uid(),
        "error": {"code": "CREDENTIAL_INVALID"},
    }
    path.write_text(json.dumps(result), encoding="utf-8")
    operation = {
        "id": result["operation_id"],
        "platform": "baidu",
        "execution": {"engine_build_id": "fixture", "result_path": str(path)},
    }
    with pytest.raises(ValueError, match="unconfirmed credential failure"):
        Accounts(service)._evidence(operation)


def test_invalid_baidu_validation_and_browse_recover_with_same_uid(tmp_path):
    exe = _find_fixture_exe()
    if not exe:
        pytest.skip("requires baidu protocol fixture")
    fixture = ConfigurableMockBaidu()
    cfg = _make_config(tmp_path, exe, fixture.base_url)
    database = db.Database(cfg)
    service = Service(database)
    accounts = Accounts(service)
    try:
        with TestClient(
            create_app(cfg, database, service),
            base_url=cfg.api_url,
            headers={"X-Upload-Platform-Client": "cli-v1"},
        ) as api:
            account = _login_baidu(api)

            def reasons():
                rows = api.get("/api/v1/accounts?view=summary").json()["items"]
                return next(row["block_reasons"] for row in rows if row["id"] == account)

            with fixture.lock:
                fixture.valid_tokens.clear()
            accounts.startup_validate()
            accounts.run_automatic_once()
            assert reasons() == ["credential_invalid"]
            source = tmp_path / "queued.txt"
            source.write_bytes(b"queued")
            read = {"Sec-Fetch-Site": "same-origin"}
            token = api.get("/api/v1/dashboard/session", headers=read).json()["csrf_token"]
            draft = api.post(
                "/api/v1/dashboard/baidu-drafts/preview",
                headers={
                    **read,
                    "Origin": cfg.api_url.rstrip("/"),
                    "X-Upload-Platform-CSRF": token,
                    "Idempotency-Key": uid(),
                },
                json={"paths": [str(source)], "account_id": account, "remote_directory": "/"},
            )
            assert draft.status_code == 200, draft.text
            sent = api.post(
                "/api/v1/submissions",
                headers={"Idempotency-Key": uid()},
                json={"preview_id": draft.json()["preview_id"]},
            )
            assert sent.status_code == 201, sent.text
            store = ExecutionStore(database)
            store.register()
            assert store.claim() is None
            with fixture.lock:
                fixture.valid_tokens[fixture.login_bduss] = (
                    fixture.login_uid,
                    fixture.login_username,
                )
            assert _login_baidu(api) == account
            assert reasons() == []
            with database.read() as conn:
                old = db.get(conn, db.accounts, account)
            with fixture.lock:
                fixture.valid_tokens.clear()
            browse = api.get(f"/api/v1/accounts/{account}/remote-directories")
            assert browse.status_code == 409 and browse.json()["code"] == "credential_invalid"
            assert reasons() == ["credential_invalid"] and store.claim() is None
            with fixture.lock:
                fixture.valid_tokens[fixture.login_bduss] = (
                    fixture.login_uid,
                    fixture.login_username,
                )
            assert _login_baidu(api) == account
            with database.transaction() as conn:
                assert (
                    db.get(conn, db.accounts, account)["credential_reference"]
                    != old["credential_reference"]
                )
                schedule_renewal(conn, account, old, service.clock())
                assert not conn.scalar(
                    select(db.account_maintenance.c.id).where(
                        db.account_maintenance.c.kind == "renew"
                    )
                )
            assert reasons() == []
            _drain_sync(store, Supervisor(store))
            assert service.task(sent.json()["task_ids"][0])["status"] == "SUCCEEDED"
            assert fixture.create_calls == ["/queued.txt"]
    finally:
        fixture.close()
        database.close()


def test_p3_worker_e2e_single_concurrency_no_deadlock_and_credential_invalid_blocks_account(
    tmp_path,
):
    exe = _find_fixture_exe()
    if exe is None:
        pytest.skip("requires separately built baidu-upload-engine protocol-fixture executable")

    fixture = ConfigurableMockBaidu()
    cfg = _make_config(tmp_path, exe, fixture.base_url)
    database = db.Database(cfg)
    database.initialize()
    worker_db = db.Database(cfg)
    service = Service(database)
    stop_event = threading.Event()
    worker_thread = None
    try:
        with TestClient(
            create_app(cfg, database, service),
            base_url=cfg.api_url,
            headers={"X-Upload-Platform-Client": "cli-v1"},
        ) as api:
            account_id = _login_baidu(api)

            # Start real Worker thread with dedicated DB pool & real wall clock!
            worker = Worker(worker_db, stop=stop_event)
            worker_thread = threading.Thread(target=worker.run, daemon=True)
            worker_thread.start()

            # Wait for startup_validate maintenance row to appear and finish cleanly
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                with database.read() as conn:
                    val_rows = db.many(
                        conn,
                        select(db.account_maintenance).where(
                            db.account_maintenance.c.account_id == account_id,
                            db.account_maintenance.c.kind == "validate",
                        ),
                    )
                if val_rows and all(r["status"] == "SUCCEEDED" for r in val_rows):
                    break
                time.sleep(0.1)
            assert val_rows and all(r["status"] == "SUCCEEDED" for r in val_rows)

            # Submit folder tree with nested dirs, empty dir, and 2 files -> Worker runs end-to-end under concurrency=1 without deadlock!
            w1_dir = tmp_path / "worker-e2e"
            (w1_dir / "资料" / "子项" / "纯空").mkdir(parents=True)
            (w1_dir / "资料" / "a.txt").write_bytes(b"file-a")
            (w1_dir / "资料" / "子项" / "b.txt").write_bytes(b"file-b")
            w1 = uid()
            m1 = {
                "version": 2,
                "work": {"id": w1, "ready": True, "title": "Worker端到端目录树"},
                "assets": {
                    "files": [
                        {"id": "fa", "path": "资料/a.txt"},
                        {"id": "fb", "path": "资料/子项/b.txt"},
                    ]
                },
                "upload_units": [
                    {
                        "id": "u_w1",
                        "mode": "file_set",
                        "files": [
                            {"asset": "fa", "relative_path": "资料/a.txt"},
                            {"asset": "fb", "relative_path": "资料/子项/b.txt"},
                        ],
                        "directories": [
                            {"id": "d1", "relative_path": "资料"},
                            {"id": "d2", "relative_path": "资料/子项"},
                            {"id": "d3", "relative_path": "资料/子项/纯空"},
                        ],
                        "targets": [
                            {
                                "platform": "baidu",
                                "account": account_id,
                                "enabled": True,
                                "options": {"remote_directory": "/归档", "conflict_policy": "fail"},
                            }
                        ],
                    }
                ],
            }
            service.registration(uid(), Registration(directory=str(w1_dir), manifest=m1))
            _, sub1 = service.submit(w1, uid(), Submission(directory=str(w1_dir), manifest=m1))

            deadline = time.monotonic() + 30
            batch_status = None
            while time.monotonic() < deadline:
                batch_status = api.get(f"/api/v1/batches/{sub1['batch_id']}").json()
                if batch_status["status"] == "SUCCEEDED":
                    break
                time.sleep(0.1)
            assert batch_status is not None and batch_status["status"] == "SUCCEEDED", batch_status
            assert len(batch_status["directory_operations"]) == 4
            assert len(batch_status["tasks"]) == 2

            # Revoke token -> next upload hits CREDENTIAL_INVALID -> account blocked with NO auto renew row, queued sibling NOT claimed!
            with fixture.lock:
                fixture.valid_tokens.clear()

            w2_dir = tmp_path / "cred-invalid"
            w2_dir.mkdir(parents=True)
            (w2_dir / "one.txt").write_bytes(b"1")
            (w2_dir / "two.txt").write_bytes(b"2")
            w2 = uid()
            m2 = {
                "version": 2,
                "work": {"id": w2, "ready": True, "title": "凭据失效阻塞"},
                "assets": {
                    "files": [
                        {"id": "f1", "path": "one.txt"},
                        {"id": "f2", "path": "two.txt"},
                    ]
                },
                "upload_units": [
                    {
                        "id": "u_w2",
                        "mode": "file_set",
                        "files": [
                            {"asset": "f1", "relative_path": "one.txt"},
                            {"asset": "f2", "relative_path": "two.txt"},
                        ],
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
            service.registration(uid(), Registration(directory=str(w2_dir), manifest=m2))
            _, sub2 = service.submit(w2, uid(), Submission(directory=str(w2_dir), manifest=m2))

            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                with database.read() as conn:
                    blocks = db.many(
                        conn,
                        select(db.account_blocks).where(
                            db.account_blocks.c.account_id == account_id,
                            db.account_blocks.c.reason == "credential_invalid",
                        ),
                    )
                if blocks:
                    break
                time.sleep(0.1)
            assert blocks, "expected credential_invalid block on Baidu account"
            # Wait briefly to prove Worker does NOT claim the second queued task while blocked!
            time.sleep(0.5)
            statuses = [service.task(t["task_id"])["status"] for t in sub2["tasks"]]
            assert "FAILED" in statuses
            assert "QUEUED" in statuses
            with database.read() as conn:
                renew_rows = db.many(
                    conn,
                    select(db.account_maintenance).where(
                        db.account_maintenance.c.account_id == account_id,
                        db.account_maintenance.c.kind == "renew",
                    ),
                )
            assert renew_rows == []
            # Stop Worker cleanly BEFORE TestClient closes!
            stop_event.set()
            worker_thread.join(timeout=15)
            worker_thread = None
    finally:
        stop_event.set()
        if worker_thread is not None:
            worker_thread.join(timeout=15)
        worker_db.close()
        database.close()
        fixture.close()
