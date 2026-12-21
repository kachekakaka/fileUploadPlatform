"""P4 集成测试：无原目录污染的百度手动上传草稿、重解析点拦截、统一提交、批次列表、面板鉴权与页面路由。"""

from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import insert, select

from upload_platform.adapters.baidu.config import BaiduEngineConfig
from upload_platform.api.app import create_app
from upload_platform.application import drafts, submissions
from upload_platform.application.service import Service
from upload_platform.config import Config
from upload_platform.domain.core import Problem, uid
from upload_platform.execution.leases import ExecutionStore
from upload_platform.infrastructure import database as db


def _baidu_env(tmp_path: Path, clock):
    exe = tmp_path / "baidu-upload-engine.exe"
    exe.write_bytes(b"MZstub")
    caps_file = tmp_path / "baidu-caps.json"
    caps_file.write_text(
        json.dumps(
            {
                "engine_build_id": "bdu-0.2.0",
                "protocol_version": 1,
                "fixture_mode": False,
                "supervised_exec": True,
                "auth_routes": ["qr"],
                "login_interaction": {
                    "version": 1,
                    "modes": ["machine"],
                    "image_type": "image/png",
                },
                "chunk_concurrency": 1,
                "implemented_conflict_fail": True,
                "implemented_zero_byte": True,
                "implemented_empty_dir": True,
                "verified_supervised_exec": False,
            }
        ),
        encoding="utf-8",
    )
    cfg = Config(
        tmp_path / "core",
        baidu=BaiduEngineConfig(
            executable=exe,
            build_id="bdu-0.2.0",
            capabilities_file=caps_file,
            state_root=tmp_path / "baidu-private",
        ),
    )
    database = db.Database(cfg)
    database.initialize()
    account_id = uid()
    with database.transaction() as conn:
        conn.execute(
            insert(db.accounts).values(
                id=account_id,
                platform="baidu",
                reference="baidu:1516492853",
                display_name="百度面板测试号",
                concurrency_limit=1,
                remote_user_id="1516492853",
                credential_reference=f"1516492853-{uid()}.json",
                preferences={
                    "default_remote_directory": "/备份",
                    "recent_remote_directories": ["/备份"],
                    "vip_type": 0,
                },
            )
        )
    return cfg, database, Service(database, clock), account_id


def _dash_headers(api: TestClient, origin: str):
    read = {"Sec-Fetch-Site": "same-origin"}
    csrf = api.get("/api/v1/dashboard/session", headers=read).json()["csrf_token"]
    write = {
        "Sec-Fetch-Site": "same-origin",
        "Origin": origin.rstrip("/"),
        "X-Upload-Platform-CSRF": csrf,
    }
    return read, write


def test_p4_manual_baidu_draft_preview_no_source_pollution_unified_submit_and_batches(
    tmp_path, clock
):
    cfg, database, service, account_id = _baidu_env(tmp_path, clock)
    try:
        # Prepare user's clean local folder with nested file, 0-byte file, and empty directory
        user_parent = tmp_path / "资料"
        project_dir = user_parent / "项目A"
        (project_dir / "空子目录").mkdir(parents=True)
        (project_dir / "文档.txt").write_bytes(b"hello baidu draft")
        (project_dir / "空文件.txt").write_bytes(b"")

        with TestClient(create_app(cfg, database, service), base_url=cfg.api_url) as api:
            read_h, write_h = _dash_headers(api, cfg.api_url)

            # 1. Account summary exposes safe preferences and NEVER leaks credential_reference
            acct_summary = api.get("/api/v1/accounts?view=summary", headers=read_h)
            assert acct_summary.status_code == 200
            assert "credential_reference" not in acct_summary.text
            baidu_item = next(x for x in acct_summary.json()["items"] if x["id"] == account_id)
            assert baidu_item["preferences"]["default_remote_directory"] == "/备份"

            # 2. Non-dashboard call to baidu-drafts/preview is rejected with 403
            forbidden = api.post(
                "/api/v1/dashboard/baidu-drafts/preview",
                headers={"X-Upload-Platform-Client": "cli-v1", "Idempotency-Key": uid()},
                json={
                    "account_id": account_id,
                    "remote_directory": "/备份",
                    "paths": [str(project_dir)],
                },
            )
            assert forbidden.status_code == 403

            # 3. Dashboard builds private draft & unified preview without touching user's folder!
            prev_res = api.post(
                "/api/v1/dashboard/baidu-drafts/preview",
                headers={**write_h, "Idempotency-Key": uid()},
                json={
                    "account_id": account_id,
                    "remote_directory": "/备份",
                    "paths": [str(project_dir)],
                    "keep_top_directory": True,
                },
            )
            assert prev_res.status_code == 200, prev_res.text
            prev = prev_res.json()
            assert prev["summary"] == {
                "file_count": 2,
                "directory_count": 2,
                "empty_directory_count": 1,
                "zero_byte_count": 1,
                "total_bytes": len(b"hello baidu draft"),
            }
            assert {f["remote_path"] for f in prev["files"]} == {
                "/备份/项目A/文档.txt",
                "/备份/项目A/空文件.txt",
            }
            assert {d["remote_path"] for d in prev["directories"]} == {
                "/备份/项目A",
                "/备份/项目A/空子目录",
            }
            # ZERO upload.yaml pollution in user's original directory or parent!
            assert not (project_dir / "upload.yaml").exists()
            assert not (user_parent / "upload.yaml").exists()
            # Private draft exists under Core data_dir/drafts/{draft_id}/upload.yaml
            assert (cfg.data_dir / "drafts" / prev["draft_id"] / "upload.yaml").is_file()

            # 4. Updating existing draft preserves work_id
            prev2_res = api.post(
                "/api/v1/dashboard/baidu-drafts/preview",
                headers={**write_h, "Idempotency-Key": uid()},
                json={
                    "draft_id": prev["draft_id"],
                    "title": "自定义批次标题",
                    "account_id": account_id,
                    "remote_directory": "/新归档",
                    "paths": [str(project_dir)],
                    "keep_top_directory": True,
                },
            )
            assert prev2_res.status_code == 200, prev2_res.text
            prev2 = prev2_res.json()
            assert prev2["draft_id"] == prev["draft_id"]
            assert prev2["work_id"] == prev["work_id"]
            assert {f["remote_path"] for f in prev2["files"]} == {
                "/新归档/项目A/文档.txt",
                "/新归档/项目A/空文件.txt",
            }

            # 5. Submit via exact unified POST /api/v1/submissions!
            sub_key = uid()
            sub_res = api.post(
                "/api/v1/submissions",
                headers={
                    "Content-Type": "application/json",
                    "Idempotency-Key": sub_key,
                },
                json={
                    "preview_id": prev2["preview_id"],
                    "execution": {"type": "immediate"},
                    "source": {"application": "dashboard_manual", "kind": "baidu_file_set"},
                },
            )
            assert sub_res.status_code == 201, sub_res.text
            receipt = sub_res.json()
            assert receipt["work_id"] == prev2["work_id"]
            assert receipt["batch_id"]
            assert len(receipt["task_ids"]) == 2
            assert len(receipt["directory_operation_ids"]) == 3
            progress_url = f"/api/v1/dashboard/batches/{receipt['batch_id']}"
            progress = api.get(progress_url, headers=read_h)
            assert progress.status_code == 200, progress.text
            assert [t["id"] for t in progress.json()["tasks"]] == receipt["task_ids"]
            assert [d["id"] for d in progress.json()["directory_operations"]] == receipt[
                "directory_operation_ids"
            ]
            assert all(
                k not in progress.text
                for k in (
                    "manifest",
                    "snapshot",
                    "credential_reference",
                    "state_root",
                    "asset_root",
                )
            )
            assert api.get(progress_url).status_code == 403
            assert (
                api.get(
                    progress_url, headers={**read_h, "X-Upload-Platform-Deployment": uid()}
                ).status_code
                == 409
            )

            # 6. GET /api/v1/batches & /batches/{id} accessible from dashboard!
            batches_res = api.get("/api/v1/batches", headers=read_h)
            assert batches_res.status_code == 200
            assert len(batches_res.json()["items"]) == 1
            b_summary = batches_res.json()["items"][0]
            assert b_summary["id"] == receipt["batch_id"]
            assert b_summary["title"] == "自定义批次标题"
            assert b_summary["task_count"] == 2
            assert b_summary["directory_count"] == 3

            # 7. SPA page routes /upload & /batches/{id} (incl. /embed/batches/{id}) work cleanly!
            if (Path(__file__).resolve().parents[2] / "web" / "dist" / "index.html").is_file():
                assert api.get("/upload").status_code == 200
                assert api.get(f"/batches/{receipt['batch_id']}").status_code == 200
                assert api.get(f"/embed/batches/{receipt['batch_id']}").status_code == 200
                assert api.get("/embed/app/upload").status_code == 200
                assert api.get(f"/embed/app/batches/{receipt['batch_id']}").status_code == 200

            # 8. Editing an ALREADY-SUBMITTED draft_id auto-forks a new draft_id/work_id, leaving original manifest untouched!
            orig_manifest_bytes = (
                cfg.data_dir / "drafts" / prev2["draft_id"] / "upload.yaml"
            ).read_bytes()
            fork_res = api.post(
                "/api/v1/dashboard/baidu-drafts/preview",
                headers={**write_h, "Idempotency-Key": uid()},
                json={
                    "draft_id": prev2["draft_id"],
                    "title": "第二次新批次",
                    "account_id": account_id,
                    "remote_directory": "/第二批",
                    "paths": [str(project_dir)],
                    "keep_top_directory": False,
                },
            )
            assert fork_res.status_code == 200, fork_res.text
            forked = fork_res.json()
            assert forked["draft_id"] != prev2["draft_id"]
            assert forked["work_id"] != prev2["work_id"]
            # keep_top_directory=False places contents directly under /第二批
            assert {f["remote_path"] for f in forked["files"]} == {
                "/第二批/文档.txt",
                "/第二批/空文件.txt",
            }
            # Original submitted batch's upload.yaml is 100% untouched!
            assert (
                cfg.data_dir / "drafts" / prev2["draft_id"] / "upload.yaml"
            ).read_bytes() == orig_manifest_bytes

            # 9. Submit second batch with later timestamp -> GET /api/v1/batches returns newest first with cursor pagination!
            clock.value += 60
            sub2_res = api.post(
                "/api/v1/submissions",
                headers={"Content-Type": "application/json", "Idempotency-Key": uid()},
                json={
                    "preview_id": forked["preview_id"],
                    "execution": {"type": "immediate"},
                    "source": {"application": "dashboard_manual", "kind": "baidu_file_set"},
                },
            )
            assert sub2_res.status_code == 201, sub2_res.text
            batch2_id = sub2_res.json()["batch_id"]

            page1 = api.get("/api/v1/batches?limit=1", headers=read_h).json()
            assert len(page1["items"]) == 1
            assert page1["items"][0]["id"] == batch2_id
            assert page1["next_cursor"] is not None
            page2 = api.get(
                f"/api/v1/batches?limit=1&cursor={page1['next_cursor']}", headers=read_h
            ).json()
            assert len(page2["items"]) == 1
            assert page2["items"][0]["id"] == receipt["batch_id"]
    finally:
        database.close()


def test_draft_single_pass_size_and_preview_id_submit_contract(tmp_path, clock, monkeypatch):
    cfg, database, service, account = _baidu_env(tmp_path, clock)
    try:
        unified = submissions.UnifiedSubmissions(service)
        manual = drafts.BaiduUploadDrafts(service, unified)
        folder = tmp_path / "资料"
        (folder / "空目录").mkdir(parents=True)
        source = folder / "测试.txt"
        source.write_bytes(b"")
        request = drafts.DraftBuildRequest(
            account_id=account, remote_directory="/备份", paths=[str(folder)]
        )
        parse = submissions.parse_yaml
        parsed = []

        def track_parse(text):
            parsed.append(text)
            return parse(text)

        monkeypatch.setattr(submissions, "parse_yaml", track_parse)
        preview = manual.build_and_preview(request)
        assert not parsed
        assert preview.summary.total_bytes == preview.files[0].size == 0
        assert preview.files[0].is_zero_byte and preview.summary.zero_byte_count == 1
        assert any("1 个 0 字节文件" in warning for warning in preview.warnings)
        assert preview.summary.directory_count == 2
        assert [d.remote_path for d in preview.directories] == ["/备份/资料", "/备份/资料/空目录"]

        path = cfg.data_dir / "drafts" / preview.draft_id / "upload.yaml"
        paths = submissions.SubmissionPaths(manifest_path=str(path), asset_root=preview.asset_root)
        public = unified.preview(paths)
        assert len(parsed) == 1
        assert (
            preview.config_version
            == public["config_version"]
            == submissions.version(path.read_bytes())
        )
        body = submissions.ManualSubmission(preview_id=preview.preview_id)
        key = uid()
        original_yaml = path.read_bytes()
        path.write_bytes(original_yaml + b"\n# edited\n")
        with pytest.raises(Problem) as error:
            unified.submit(key, body)
        assert error.value.code == "version_conflict"
        with database.read() as conn:
            for table in (db.submission_batches, db.tasks, db.directory_operations, db.idempotency):
                assert conn.execute(select(table)).first() is None
        path.write_bytes(original_yaml)
        receipt = unified.submit(key, body)[1]
        assert len(parsed) == 2  # 外部预览和正式首次受理各解析一次，版本冲突前不解析
        batch = service.batch(receipt["batch_id"])
        assert batch["manifest_snapshot"] == public["manifest"]
        snapshot = batch["tasks"][0]["snapshot"]
        assert "manifest" not in snapshot and "manifest_batch_id" not in snapshot
        assert snapshot["config_version"] == preview.config_version
        assert snapshot["remote_path"] == preview.files[0].remote_path == "/备份/资料/测试.txt"
        assert service.task(receipt["task_ids"][0])["snapshot"]["manifest"] == public["manifest"]
        path.rename(path.with_suffix(".moved"))
        assert unified.submit(key, body)[1] == receipt
        assert len(parsed) == 2
    finally:
        database.close()


def test_submit_cannot_follow_replaced_draft_root(tmp_path, clock):
    _, database, service, account = _baidu_env(tmp_path, clock)
    try:
        unified = submissions.UnifiedSubmissions(service)
        folder, other = tmp_path / "source", tmp_path / "other"
        for path in (folder, other):
            path.mkdir()
            (path / "one.txt").write_text(path.name)
        preview = drafts.BaiduUploadDrafts(service, unified).build_and_preview(
            drafts.DraftBuildRequest(
                account_id=account,
                remote_directory="/",
                paths=[str(folder)],
                keep_top_directory=False,
            )
        )
        folder.rename(tmp_path / "original")
        subprocess.run(
            [
                "pwsh",
                "-NoProfile",
                "-Command",
                "New-Item -ItemType Junction -Path $env:LINK_PATH -Target $env:LINK_TARGET",
            ],
            env={**os.environ, "LINK_PATH": str(folder), "LINK_TARGET": str(other)},
            check=True,
            capture_output=True,
        )
        with pytest.raises(Problem) as error:
            unified.submit(uid(), submissions.ManualSubmission(preview_id=preview.preview_id))
        assert error.value.code == "unsupported_reparse_point"
        with database.read() as conn:
            assert conn.execute(select(db.submission_batches)).first() is None
    finally:
        database.close()


def test_directory_only_stream_reuses_draft_and_matches_json(tmp_path, clock):
    cfg, database, service, account = _baidu_env(tmp_path, clock)
    folder = tmp_path / "纯目录"
    (folder / "空子目录").mkdir(parents=True)
    route = "/api/v1/dashboard/baidu-drafts/preview"
    body = {"account_id": account, "remote_directory": "/备份", "paths": [str(folder)]}
    with TestClient(create_app(cfg, database, service), base_url=cfg.api_url) as client:
        _, headers = _dash_headers(client, cfg.api_url)
        old = client.post(route, json=body, headers=headers).json()
        body["draft_id"] = old["draft_id"]
        streamed = client.post(route + "?progress=1", json=body, headers=headers)
        lines = [json.loads(line) for line in streamed.iter_lines()]
        assert all(item["phase"] != "files" for item in lines[:-1])
        assert lines[-1]["type"] == "result"
        current = lines[-1]["data"]
        assert current.pop("preview_id") != old.pop("preview_id")
        assert current == old and current["summary"]["empty_directory_count"] == 1


def test_draft_scan_progress_and_early_limit(tmp_path, clock, monkeypatch):
    cfg, database, service, account = _baidu_env(tmp_path, clock)
    try:
        folder = tmp_path / "选区"
        (folder / "空子目录").mkdir(parents=True)
        (folder / "素材.txt").write_bytes(b"content")
        request = drafts.DraftBuildRequest(
            account_id=account, remote_directory="/", paths=[str(folder)]
        )
        manual = drafts.BaiduUploadDrafts(service, submissions.UnifiedSubmissions(service))
        monkeypatch.setattr(drafts, "MAX_DRAFT_ENTRIES", 3)
        updates = []
        result = manual.build_and_preview(
            request, progress=lambda phase, **counts: updates.append((phase, counts))
        )
        assert result.summary.directory_count == 2 and result.summary.file_count == 1
        assert [counts for phase, counts in updates if phase == "scan"] == [
            {"found": 1, "done": 0},
            {"found": 2, "done": 0},
            {"found": 2, "done": 1},
            {"found": 2, "done": 2},
        ]
        assert ("manifest", {}) in updates
        assert ("finalize", {}) in updates
        assert not any(phase in ("files", "directories") for phase, _ in updates)
        (folder / "多一项.txt").touch()
        updates.clear()
        with pytest.raises(Problem) as error:
            manual.build_and_preview(
                request, progress=lambda phase, **counts: updates.append((phase, counts))
            )
        assert error.value.code == "draft_too_large"
        assert all(phase == "scan" and not counts["done"] for phase, counts in updates)
        assert len(list((cfg.data_dir / "drafts").iterdir())) == 1
        request.paths = [str(folder / "素材.txt"), str(folder / "多一项.txt")]
        updates.clear()
        manual.build_and_preview(
            request, progress=lambda phase, **counts: updates.append((phase, counts))
        )
        assert updates[:2] == [
            ("scan", {"found": 2, "done": 1}),
            ("scan", {"found": 2, "done": 2}),
        ]
    finally:
        database.close()


def test_replaced_and_oversized_draft_cannot_issue_preview(tmp_path, clock, monkeypatch):
    _, database, service, account = _baidu_env(tmp_path, clock)
    try:
        unified = submissions.UnifiedSubmissions(service)
        manual = drafts.BaiduUploadDrafts(service, unified)
        source = tmp_path / "one.txt"
        source.write_bytes(b"a")
        request = drafts.DraftBuildRequest(
            account_id=account, remote_directory="/", paths=[str(source)]
        )
        first = manual.build_and_preview(request)
        request.draft_id = first.draft_id
        write = drafts.atomic_write

        def replace_before_read(path, text):
            write(path, text)
            write(path, text + "\n# another edit\n")

        with monkeypatch.context() as change:
            change.setattr(drafts, "atomic_write", replace_before_read)
            with pytest.raises(Problem) as error:
                manual.build_and_preview(request)
            assert error.value.code == "version_conflict"
        with pytest.raises(Problem) as stale:
            unified.submit(uid(), submissions.ManualSubmission(preview_id=first.preview_id))
        assert stale.value.code == "version_conflict"
        monkeypatch.setattr(database, "config", replace(database.config, max_manifest_bytes=32))
        with pytest.raises(Problem) as oversized:
            manual.build_and_preview(request)
        assert oversized.value.code == "invalid_manifest"
        assert list(unified.previews) == [first.preview_id]
    finally:
        database.close()


def test_p4_cross_subfolder_multiselection_overlap_rejection_and_unverified_queue(tmp_path, clock):
    cfg, database, service, account_id = _baidu_env(tmp_path, clock)
    try:
        base = tmp_path / "multi"
        (base / "组1").mkdir(parents=True)
        (base / "组2").mkdir(parents=True)
        f1 = base / "组1" / "A.txt"
        f2 = base / "组2" / "B.txt"
        f1.write_bytes(b"aaa")
        f2.write_bytes(b"bbb")

        with TestClient(create_app(cfg, database, service), base_url=cfg.api_url) as api:
            _, write_h = _dash_headers(api, cfg.api_url)

            # 1. Cross-subfolder multi-selection succeeds with explicit ancestor dirs (组1, 组2) & preserved casing!
            ok = api.post(
                "/api/v1/dashboard/baidu-drafts/preview",
                headers={**write_h, "Idempotency-Key": uid()},
                json={
                    "account_id": account_id,
                    "remote_directory": "/合集",
                    "paths": [str(f1), str(f2)],
                    "keep_top_directory": True,
                },
            )
            assert ok.status_code == 200, ok.text
            body = ok.json()
            assert {f["remote_path"] for f in body["files"]} == {
                "/合集/组1/A.txt",
                "/合集/组2/B.txt",
            }
            assert {d["remote_path"] for d in body["directories"]} == {"/合集/组1", "/合集/组2"}

            # 2. Parent + child overlap explicitly rejected with duplicate_source_file
            overlap = api.post(
                "/api/v1/dashboard/baidu-drafts/preview",
                headers={**write_h, "Idempotency-Key": uid()},
                json={
                    "account_id": account_id,
                    "remote_directory": "/合集",
                    "paths": [str(base / "组1"), str(f1)],
                },
            )
            assert overlap.status_code == 422
            assert overlap.json()["code"] == "duplicate_source_file"

            # 3. keep_top_directory=False rejected on multi-selection
            bad_flat = api.post(
                "/api/v1/dashboard/baidu-drafts/preview",
                headers={**write_h, "Idempotency-Key": uid()},
                json={
                    "account_id": account_id,
                    "remote_directory": "/合集",
                    "paths": [str(f1), str(f2)],
                    "keep_top_directory": False,
                },
            )
            assert bad_flat.status_code == 422
            assert bad_flat.json()["code"] == "invalid_request"

            # 本地预览及提交均可继续。远端目录和文件领取仍由账号状态控制。
            with database.transaction() as conn:
                conn.execute(
                    insert(db.account_blocks).values(
                        id=uid(),
                        account_id=account_id,
                        reason="credential_unverified",
                        owner="ref-1",
                        created_at=clock(),
                    )
                )
            draft = api.post(
                "/api/v1/dashboard/baidu-drafts/preview",
                headers={**write_h, "Idempotency-Key": uid()},
                json={
                    "account_id": account_id,
                    "remote_directory": "/",
                    "paths": [str(f1)],
                },
            )
            assert draft.status_code == 200, draft.text
            key = {"Idempotency-Key": uid()}
            request = {"preview_id": draft.json()["preview_id"]}
            submitted = api.post("/api/v1/submissions", headers=key, json=request)
            assert submitted.status_code == 201, submitted.text
            receipt = submitted.json()
            (task_id,) = receipt["task_ids"]
            store = ExecutionStore(database, clock=clock)
            store.register()
            assert store.claim() is None
            progress_url = "/api/v1/dashboard/batches/" + receipt["batch_id"]
            read = {"Sec-Fetch-Site": "same-origin"}
            assert api.get(progress_url, headers=read).json()["waiting_accounts"] == [
                dict(
                    id=account_id,
                    display_name="百度面板测试号",
                    platform="baidu",
                    enabled=True,
                    block_reasons=["credential_unverified"],
                    count=1,
                )
            ]
            browse = api.get(f"/api/v1/accounts/{account_id}/remote-directories", headers=read)
            assert browse.status_code == 409
            with database.transaction() as conn:
                conn.execute(
                    db.account_blocks.delete().where(db.account_blocks.c.account_id == account_id)
                )
                conn.execute(
                    db.accounts.update().where(db.accounts.c.id == account_id).values(enabled=False)
                )
            disabled = api.post(
                "/api/v1/dashboard/baidu-drafts/preview",
                headers={**write_h, "Idempotency-Key": uid()},
                json={"account_id": account_id, "remote_directory": "/", "paths": [str(f1)]},
            )
            assert disabled.status_code == 409 and disabled.json()["code"] == "account_disabled"
            assert api.post("/api/v1/submissions", headers=key, json=request).json() == receipt
            assert api.get("/api/v1/submissions/result", headers=key).json() == receipt
            assert store.claim() is None
            with database.transaction() as conn:
                conn.execute(
                    db.accounts.update().where(db.accounts.c.id == account_id).values(enabled=True)
                )
            assert api.get(progress_url, headers=read).json()["waiting_accounts"] == []
            assert store.claim()["task_id"] == task_id
            assert store.claim() is None
    finally:
        database.close()


def test_p4_manual_baidu_draft_rejects_junction_reparse_point_and_drive_root(tmp_path, clock):
    cfg, database, service, account_id = _baidu_env(tmp_path, clock)
    try:
        real_target = tmp_path / "external_secret"
        real_target.mkdir()
        (real_target / "secret.txt").write_bytes(b"outside")
        folder = tmp_path / "folder_with_junction"
        folder.mkdir()
        junction = folder / "linked_dir"
        created = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction), str(real_target)],
            capture_output=True,
            text=True,
            check=False,
        )
        if created.returncode != 0:
            pytest.skip("Unable to create Windows junction in this environment")

        with TestClient(create_app(cfg, database, service), base_url=cfg.api_url) as api:
            _, write_h = _dash_headers(api, cfg.api_url)

            # 1. Junction inside selected folder must be rejected
            res_j = api.post(
                "/api/v1/dashboard/baidu-drafts/preview",
                headers={**write_h, "Idempotency-Key": uid()},
                json={
                    "account_id": account_id,
                    "remote_directory": "/备份",
                    "paths": [str(folder)],
                },
            )
            assert res_j.status_code == 422, res_j.text
            assert res_j.json()["code"] == "unsupported_reparse_point"

            # 2. Drive root directly rejected
            drive_root = os.path.splitdrive(str(tmp_path))[0] + "\\"
            res_root = api.post(
                "/api/v1/dashboard/baidu-drafts/preview",
                headers={**write_h, "Idempotency-Key": uid()},
                json={
                    "account_id": account_id,
                    "remote_directory": "/备份",
                    "paths": [drive_root],
                },
            )
            assert res_root.status_code == 422, res_root.text
            assert res_root.json()["code"] == "invalid_path"
    finally:
        database.close()
