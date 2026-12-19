from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from threading import Barrier

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import insert, select, update
from sqlalchemy.exc import IntegrityError

from conftest import save_manifest
from helpers.claim_queue import count_claim_reads, queue_settlements
from upload_platform.adapters.baidu.config import BaiduEngineConfig
from upload_platform.api.app import create_app
from upload_platform.application.contracts import Empty, Registration, ScheduleRequest, Submission
from upload_platform.application.service import Service
from upload_platform.application.submissions import (
    ManualSubmission,
    SubmissionPaths,
    UnifiedSubmissions,
    version,
)
from upload_platform.config import Config
from upload_platform.domain.core import Problem, uid
from upload_platform.execution.leases import ExecutionStore
from upload_platform.infrastructure import database as db
from upload_platform.scheduling.runtime import ScheduleService, Scheduler


def _baidu_env(tmp_path: Path, clock):
    exe = tmp_path / "baidu-upload-engine.exe"
    exe.write_bytes(b"MZstub")
    caps = tmp_path / "baidu-caps.json"
    caps.write_text(
        json.dumps(
            {
                "engine_build_id": "bdu-0.1.0-p0",
                "protocol_version": 1,
                "fixture_mode": False,
                "auth_routes": ["qr"],
                "chunk_concurrency": 1,
                "implemented_conflict_fail": True,
                "implemented_zero_byte": True,
                "implemented_empty_dir": True,
            }
        ),
        encoding="utf-8",
    )
    baidu_cfg = BaiduEngineConfig(
        executable=exe,
        build_id="bdu-0.1.0-p0",
        capabilities_file=caps,
        state_root=tmp_path / "baidu-private",
    )
    cfg = Config(tmp_path / "core-runtime", baidu=baidu_cfg)
    database = db.Database(cfg)
    database.initialize()
    baidu_account_id = uid()
    with database.transaction() as conn:
        conn.execute(
            insert(db.accounts).values(
                id=baidu_account_id,
                platform="baidu",
                reference="baidu:1516492853",
                display_name="百度测试号",
                concurrency_limit=1,
                remote_user_id="1516492853",
                credential_reference="1516492853-v1.json",
            )
        )
    service = Service(database, clock)
    return cfg, database, service, baidu_account_id


def _post(api, route, body, key=None):
    return api.post("/api/v1" + route, json=body, headers={"Idempotency-Key": key or uid()})


@pytest.fixture
def mixed_submission(tmp_path, clock, work_factory):
    _, database, service, account = _baidu_env(tmp_path, clock)
    try:
        directory, manifest = work_factory()
        manifest["version"] = 2
        (directory / "clips").mkdir()
        manifest["upload_units"].append(
            {
                "id": "backup",
                "mode": "file_set",
                "directories": [{"id": "folder", "relative_path": "clips"}],
                "files": [
                    {"asset": "v2", "relative_path": "clips/second.mp4"},
                    {"asset": "v1", "relative_path": "clips/first.mp4"},
                ],
                "targets": [
                    {
                        "platform": "baidu",
                        "account": account,
                        "options": {"remote_directory": "/backup", "conflict_policy": "fail"},
                    }
                ],
            }
        )
        save_manifest(directory, manifest)
        unified = UnifiedSubmissions(service)
        paths = SubmissionPaths(
            manifest_path=str(directory / "upload.yaml"), asset_root=str(directory)
        )
        preview = unified.preview(paths)
        yield unified, ManualSubmission(preview_id=preview["preview_id"]), preview["manifest"]
    finally:
        database.close()


def test_mixed_batch_pauses_only_the_account_in_maintenance(mixed_submission, clock):
    unified, body, manifest = mixed_submission
    database = unified.service.database
    account = manifest["upload_units"][-1]["targets"][0]["account"]
    with database.transaction() as conn:
        conn.execute(
            insert(db.account_blocks).values(
                id=uid(), account_id=account, reason="maintenance", owner=uid(), created_at=clock()
            )
        )
    key = uid()
    _, receipt = unified.submit(key, body)
    assert len(receipt["task_ids"]) == 3 and len(receipt["directory_operation_ids"]) == 2
    store = ExecutionStore(database, clock=clock)
    store.register()
    assert store.claim_directory() is None
    assert store.claim()["task_id"] == receipt["task_ids"][0]
    with database.transaction() as conn:
        assert not conn.scalar(
            select(db.leases.c.id).where(db.leases.c.scope == "account:" + account)
        )
        conn.execute(db.account_blocks.delete().where(db.account_blocks.c.account_id == account))
    assert store.claim_directory()["operation_id"] == receipt["directory_operation_ids"][0]
    assert store.claim_directory() is None
    assert unified.result(key) == receipt


def test_directory_claim_skips_blocked_pages_and_settles_parents(tmp_path, clock):
    _, database, service, account = _baidu_env(tmp_path, clock)
    other = uid()
    try:
        with database.transaction() as conn:
            conn.execute(
                insert(db.accounts).values(
                    id=other,
                    platform="baidu",
                    reference="baidu:8999",
                    display_name="乙",
                    remote_user_id="8999",
                    credential_reference="8999-v1.json",
                    concurrency_limit=1,
                )
            )
            conn.execute(
                insert(db.account_blocks).values(
                    id=uid(),
                    account_id=account,
                    reason="maintenance",
                    owner=uid(),
                    created_at=clock(),
                )
            )

        root = tmp_path / "dirs"
        parents = {"cancel": "CANCELLED", "expire": "EXPIRED", "both": "CANCELLED"}
        ordinary = [f"d{i}" for i in range(129)]
        files = [{"id": name, "path": f"{name}/a.txt"} for name in parents]

        def unit(target, paths, assets):
            for path in paths:
                (root / path).mkdir(parents=True)
            for asset in assets:
                (root / asset["path"]).write_bytes(b"x")
            return {
                "id": target,
                "mode": "file_set",
                "directories": [
                    {"id": path.replace("/", "-"), "relative_path": path} for path in paths
                ],
                "files": [{"asset": f["id"], "relative_path": f["path"]} for f in assets],
                "targets": [
                    {
                        "platform": "baidu",
                        "account": target,
                        "options": {"remote_directory": "/", "conflict_policy": "fail"},
                    }
                ],
            }

        manifest = {
            "version": 2,
            "work": {"id": uid(), "ready": True, "title": "目录跨页"},
            "assets": {"files": files},
            "upload_units": [
                unit(account, [*ordinary, *parents, *(f"{p}/child" for p in parents)], files),
                unit(other, ["available"], []),
            ],
        }
        service.registration(uid(), Registration(directory=str(root), manifest=manifest))
        _, batch = service.submit(
            manifest["work"]["id"], uid(), Submission(directory=str(root), manifest=manifest)
        )
        ids = {
            op["remote_path"]: op["directory_operation_id"] for op in batch["directory_operations"]
        }
        store = ExecutionStore(database, clock=clock)
        store.register()
        attempt = store.claim_directory()
        assert attempt["operation_id"] == ids["/available"]
        store.finish_directory(attempt, "retryable", proof="no_execution_intent")
        dirs = db.directory_operations
        with database.transaction() as conn:
            queue_settlements(conn, dirs, clock(), ids["/cancel"], ids["/expire"], ids["/both"])
            # 乙已经执行过一次，重试到期时不能再按首次执行的迟到窗口过期。
            conn.execute(
                update(dirs)
                .where(dirs.c.id == ids["/available"])
                .values(execution_type="scheduled", max_lateness_seconds=0)
            )
        clock.value = service.directory_operation(ids["/available"])["next_attempt_at"]
        with count_claim_reads(database, dirs) as counts:
            retried = store.claim_directory()
        assert retried["operation_id"] == ids["/available"] and retried["attempt_number"] == 2
        for name, status in parents.items():
            parent = ids["/" + name]
            assert service.directory_operation(parent)["status"] == status
            events = service.directory_event_page(parent)["items"]
            assert events[-1]["type"] == "directory_operation." + status.lower()
            child = service.directory_operation(ids[f"/{name}/child"])
            reason = "parent_directory_" + status.lower()
            assert (child["status"], child["blocked_reason"]) == ("BLOCKED", reason)
            file = next(t for t in batch["tasks"] if t["snapshot"]["item_key"] == name)
            task = service.task(file["task_id"])
            assert (task["status"], task["snapshot"]["blocked_reason"]) == ("BLOCKED", reason)
        assert counts["candidate_pages"] == 2
        with database.transaction() as conn:
            pending = conn.scalars(select(dirs.c.id).where(dirs.c.status == "QUEUED")).all()
            assert set(pending) == {ids["/" + name] for name in ordinary}
            conn.execute(
                db.account_blocks.delete().where(db.account_blocks.c.account_id == account)
            )
        assert store.claim_directory()["operation_id"] == min(pending)
        assert store.claim_directory() is None
    finally:
        database.close()


def test_first_file_set_submission_races_with_different_keys(mixed_submission, monkeypatch):
    unified, body, manifest = mixed_submission
    ready = Barrier(2, timeout=10)
    manual = unified.manual

    def prepare(request):
        result = manual(request)
        ready.wait()  # Both callers have prepared their input, neither holds the write lock.
        return result

    monkeypatch.setattr(unified, "manual", prepare)
    keys = [uid(), uid()]
    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(unified.submit, key, body) for key in keys]
    receipt = unified.result(keys[0])
    assert all(future.result() == (201, receipt) for future in futures)
    assert unified.result(keys[1]) == receipt
    assert receipt["owned_task_ids"] == receipt["task_ids"]
    assert receipt["owned_directory_operation_ids"] == receipt["directory_operation_ids"]
    with unified.service.database.read() as conn:
        assert conn.scalars(select(db.submission_batches.c.id)).all() == [receipt["batch_id"]]
        assert len(db.many(conn, select(db.ledgers))) == 3
        assert len(db.many(conn, select(db.directory_ledgers))) == 2
        assert len(db.many(conn, select(db.engine_operations))) == 4
        members = db.many(conn, select(db.batch_members).order_by(db.batch_members.c.position))
        ids = receipt["directory_operation_ids"] + receipt["task_ids"]
        assert [m["directory_operation_id"] or m["task_id"] for m in members] == ids
        assert all(m["ownership"] == "owned" for m in members)
        events = select(db.events.c.aggregate_id).where(db.events.c.aggregate_id.in_(ids))
        assert sorted(conn.scalars(events)) == sorted(ids)

    # The full legacy result must expand the same immutable batch in manifest order.
    _, legacy = unified.service.submit(receipt["work_id"], uid(), Submission())
    assert legacy["batch_id"] == receipt["batch_id"]
    assert [t["task_id"] for t in legacy["tasks"]] == receipt["task_ids"]
    assert [t["snapshot"]["item_key"] for t in legacy["tasks"][1:]] == ["v2", "v1"]
    assert all(t["snapshot"]["manifest"] == manifest for t in legacy["tasks"])


@pytest.mark.parametrize("point", ["second_member", "before_commit"])
def test_file_set_bulk_failure_rolls_back_whole_submission(mixed_submission, point):
    unified, body, _ = mixed_submission
    database = unified.service.database
    if point == "second_member":
        with database.transaction() as conn:
            conn.exec_driver_sql(
                "CREATE TRIGGER fail_member BEFORE INSERT ON batch_members WHEN NEW.position = 1 "
                "BEGIN SELECT RAISE(ABORT, 'injected member failure'); END"
            )
        error = IntegrityError
    else:

        def fail(name):
            if name == point:
                raise RuntimeError("injected commit failure")

        unified.service.fault = fail
        error = RuntimeError

    with pytest.raises(error, match="injected"):
        unified.submit(uid(), body)
    with database.read() as conn:
        for table in (
            db.works,
            db.assets,
            db.unit_assets,
            db.ledgers,
            db.directory_ledgers,
            db.tasks,
            db.directory_operations,
            db.engine_operations,
            db.submission_batches,
            db.batch_members,
            db.events,
            db.outbox,
            db.idempotency,
        ):
            assert conn.execute(select(table.c.id)).first() is None, table.name


def test_selected_retry_and_shared_history(tmp_path, clock, monkeypatch):
    from upload_platform.application.dashboard import Dashboard

    cfg, database, service, account = _baidu_env(tmp_path, clock)
    directory = tmp_path / "selected"
    directory.mkdir()
    (directory / "folder").mkdir()
    for name in ("a", "b"):
        (directory / name).write_bytes(b"test")
    work_id = uid()
    target = dict(
        account=account,
        platform="baidu",
        enabled=True,
        options=dict(remote_directory="/archive", conflict_policy="fail"),
    )
    unit = dict(
        id="u",
        mode="file_set",
        files=[dict(asset=f, relative_path="folder/" + f) for f in ("a", "b")],
        directories=[dict(id="d", relative_path="folder")],
        targets=[target],
    )
    manifest = dict(
        version=2,
        work=dict(id=work_id, title="first"),
        assets=dict(files=[dict(id=f, path=f) for f in ("a", "b")]),
        upload_units=[unit],
    )
    save_manifest(directory, manifest)
    paths = SubmissionPaths(asset_root=str(directory), manifest_path=str(directory / "upload.yaml"))
    calls = []
    caps = BaiduEngineConfig.capabilities

    def counted(engine):
        calls.append(engine)
        return caps(engine)

    monkeypatch.setattr(BaiduEngineConfig, "capabilities", counted)
    try:
        unified = UnifiedSubmissions(service)
        preview = unified.preview(paths)
        assert len(calls) == 1
        body = ManualSubmission(preview_id=preview["preview_id"])
        file = cfg.baidu.capabilities_file
        initial = file.read_bytes()
        file.write_text("{}")
        with pytest.raises(Problem) as invalid:
            unified.submit(uid(), body)
        assert invalid.value.code == "engine_incompatible"
        file.write_bytes(initial)
        key = uid()
        receipt = unified.submit(key, body)[1]
        assert len(calls) == 3
        batch_id = receipt["batch_id"]
        a, b = receipt["task_ids"]
        root, folder = receipt["directory_operation_ids"]
        with database.transaction() as conn:
            for table in (db.tasks, db.directory_operations):
                for row in db.many(conn, select(table)):
                    assert (
                        row["snapshot"]["manifest_batch_id"] == batch_id
                        and "manifest" not in row["snapshot"]
                    )
            conn.execute(update(db.tasks).where(db.tasks.c.id == a).values(status="SUCCEEDED"))
            conn.execute(update(db.tasks).where(db.tasks.c.id == b).values(status="FAILED"))
            conn.execute(update(db.directory_operations).values(status="SUCCEEDED"))
        full = preview["manifest"]
        assert (
            service.preview(work_id)["expanded"][0]["existing_task"]["snapshot"]["manifest"] == full
        )
        assert all(
            "manifest" not in r["snapshot"] and "manifest_batch_id" not in r["snapshot"]
            for r in service.listing(db.tasks)["items"]
        )
        assert all(
            "manifest" not in r["snapshot"] and "manifest_batch_id" not in r["snapshot"]
            for r in Dashboard(service, None).tasks(
                10, None, None, None, None, None, None, None, None
            )["items"]
        )
        (directory / "a").unlink()
        assert unified.submit(key, body)[1] == receipt
        for path in ("missing", "../outside"):
            manifest["assets"]["files"][1]["path"] = path
            save_manifest(directory, manifest)
            with pytest.raises(Problem) as bad_source:
                service.submit(work_id, uid(), Submission(), previous=b)
            assert bad_source.value.code in ("invalid_path", "invalid_manifest")
        manifest["assets"]["files"][1]["path"] = "b"
        target["options"]["remote_directory"] = "/changed"
        save_manifest(directory, manifest)
        with pytest.raises(Problem) as changed:
            service.submit(work_id, uid(), Submission(), previous=b)
        assert changed.value.code == "parent_directory_changed"
        with pytest.raises(Problem) as changed:
            service.resubmit_directory_operation(folder, uid(), Submission())
        assert changed.value.code == "parent_directory_changed"
        with database.read() as conn:
            assert conn.scalars(select(db.submission_batches.c.id)).all() == [batch_id]
            assert set(conn.scalars(select(db.tasks.c.id))) == {a, b}
        target["options"]["remote_directory"] = "/archive"
        manifest["work"]["title"] = "edited"
        other = uid()
        with database.transaction() as conn:
            conn.execute(
                insert(db.accounts).values(
                    id=other,
                    platform="baidu",
                    reference="baidu:42",
                    display_name="paused",
                    remote_user_id="42",
                    credential_reference="42-v1.json",
                    enabled=False,
                    concurrency_limit=1,
                )
            )
        unit["targets"].append({**target, "account": other})
        save_manifest(directory, manifest)
        with ThreadPoolExecutor(2) as pool:
            results = [
                pool.submit(service.submit, work_id, uid(), Submission(), previous=b)
                for _ in range(2)
            ]
        assert sum(f.exception() is None for f in results) == 1
        assert next(f.exception() for f in results if f.exception()).code == "resubmit_conflict"
        result = next(f.result()[1] for f in results if not f.exception())
        assert len(result["tasks"]) == 1
        new = result["tasks"][0]
        assert new["snapshot"]["manifest"]["work"]["title"] == "edited"
        assert new["snapshot"]["manifest"]["assets"]["files"] == full["assets"]["files"]
        assert service.task(new["task_id"])["parent_directory_operation_id"] == folder
        assert service.work(work_id)["manifest"] == full
        batch_view = service.batch(batch_id)
        assert batch_view["manifest_snapshot"] == full
        assert (
            "manifest" not in batch_view["tasks"][1]["snapshot"]
            and "manifest_batch_id" not in batch_view["tasks"][1]["snapshot"]
        )
        assert service.directory_operation(root)["snapshot"]["manifest"] == full
        retry_dir = service.resubmit_directory_operation(folder, uid(), Submission())[1]
        assert (
            service.directory_operation(retry_dir["directory_operation_id"])["snapshot"][
                "manifest"
            ]["work"]["title"]
            == "edited"
        )
        database.close()
        database.initialize()
        assert service.task(b)["snapshot"]["manifest"] == full
        assert unified.submit(key, body)[1] == receipt
        # New rounds retain their own source versions. A blocked child must
        # not silently use the earlier successful directory.
        current = new["task_id"]
        parent = retry_dir["directory_operation_id"]
        unit["targets"].pop()
        save_manifest(directory, manifest)
        (directory / "a").write_bytes(b"test")
        with database.transaction() as conn:
            conn.execute(
                update(db.directory_operations)
                .where(db.directory_operations.c.id == parent)
                .values(status="FAILED")
            )
            conn.execute(update(db.tasks).where(db.tasks.c.id == current).values(status="FAILED"))
        blocked = service.submit(work_id, uid(), Submission(), previous=current)[1]["tasks"][0]
        assert service.task(blocked["task_id"])["status"] == "BLOCKED"
        assert service.task(blocked["task_id"])["parent_directory_operation_id"] == parent
        current = blocked["task_id"]
        with database.transaction() as conn:
            conn.execute(
                update(db.directory_operations)
                .where(db.directory_operations.c.id == parent)
                .values(status="SUCCEEDED")
            )
        for _ in range(3):
            current = service.submit(work_id, uid(), Submission(), previous=current)[1]["tasks"][0][
                "task_id"
            ]
            with database.transaction() as conn:
                conn.execute(
                    update(db.tasks).where(db.tasks.c.id == current).values(status="FAILED")
                )
        assert service.task(blocked["task_id"])["status"] == "BLOCKED"
        again = ManualSubmission(preview_id=unified.preview(paths)["preview_id"])
        batch = unified.submit(uid(), again)[1]
        assert batch["referenced_task_ids"] == [a, current] and not batch["owned_task_ids"]
        assert batch["referenced_directory_operation_ids"] == [root, parent]
        fetched = []
        get = db.get

        def count_candidate(conn, table, identifier):
            if table is db.submission_batches:
                fetched.append(identifier)
            return get(conn, table, identifier)

        monkeypatch.setattr(db, "get", count_candidate)
        assert unified.submit(uid(), again)[1] == batch
        assert fetched == [batch["batch_id"]]
        original, latest = service.batch(batch["batch_id"])["tasks"]
        for member in (original, latest):
            assert (
                "manifest" not in member["snapshot"]
                and "manifest_batch_id" not in member["snapshot"]
            )
        original_detail = service.task(a)
        assert original_detail["snapshot"]["manifest"] == full
        assert service.task(current)["snapshot"]["manifest"]["work"]["title"] == "edited"
        # Simulate an existing v6 inline snapshot and an invalid owner pointer.
        with database.transaction() as conn:
            conn.execute(
                update(db.tasks)
                .where(db.tasks.c.id == a)
                .values(snapshot=original_detail["snapshot"])
            )
            invalid = get(conn, db.tasks, current)["snapshot"]
            invalid["manifest_batch_id"] = batch["batch_id"]
            conn.execute(update(db.tasks).where(db.tasks.c.id == current).values(snapshot=invalid))
        assert service.task(a)["snapshot"]["manifest"] == full
        damaged = service.task(current)
        assert damaged["status"] == "FAILED" and "manifest" not in damaged["snapshot"]
        assert damaged["snapshot"]["manifest_error"] == {
            "member_id": current,
            "batch_id": batch["batch_id"],
        }
    finally:
        database.close()


def test_directory_only_batch_accepted_queried_and_cancelled_via_api(tmp_path, clock):
    cfg, database, service, _ = _baidu_env(tmp_path, clock)
    try:
        work_dir = tmp_path / "dir-only-work"
        (work_dir / "空根" / "子空目录").mkdir(parents=True)
        manifest = {
            "version": 2,
            "work": {"id": uid(), "ready": True, "title": "纯空目录批次"},
            "assets": {"files": []},
            "upload_units": [
                {
                    "id": "dirs_only",
                    "mode": "file_set",
                    "files": [],
                    "directories": [
                        {"id": "d_root", "relative_path": "空根"},
                        {"id": "d_sub", "relative_path": "空根/子空目录"},
                    ],
                    "targets": [
                        {
                            "platform": "baidu",
                            "account": "baidu:1516492853",
                            "enabled": True,
                            "options": {"remote_directory": "/备份", "conflict_policy": "fail"},
                        }
                    ],
                }
            ],
        }
        save_manifest(work_dir, manifest)
        manifest_file = work_dir / "upload.yaml"
        rev = version(manifest_file.read_bytes())

        with TestClient(
            create_app(cfg, database, service),
            base_url=cfg.api_url,
            headers={"X-Upload-Platform-Client": "cli-v1"},
        ) as api:
            # Preview succeeds even with 0 files!
            prev = api.post(
                "/api/v1/submissions/preview",
                json={"manifest_path": str(manifest_file), "asset_root": str(work_dir)},
            )
            assert prev.status_code == 200, prev.text

            sub_key = uid()
            sub = api.post(
                "/api/v1/submissions",
                headers={"Idempotency-Key": sub_key},
                json={
                    "manifest_path": str(manifest_file),
                    "asset_root": str(work_dir),
                    "expected_version": rev,
                },
            )
            assert sub.status_code == 201, sub.text
            receipt = sub.json()
            assert receipt["task_ids"] == []
            assert receipt["batch_id"]
            assert len(receipt["directory_operation_ids"]) == 3

            # GET /submissions/result & /submissions/status work for directory-only batches
            res = api.get("/api/v1/submissions/result", headers={"Idempotency-Key": sub_key})
            assert res.status_code == 200 and res.json() == receipt
            st = api.get("/api/v1/submissions/status", headers={"Idempotency-Key": sub_key})
            assert st.status_code == 200
            assert st.json()["tasks"] == []
            assert len(st.json()["directory_operations"]) == 3

            # GET /batches/{batch_id} shows IN_PROGRESS and exact dependency statuses
            batch = api.get(f"/api/v1/batches/{receipt['batch_id']}").json()
            assert batch["status"] == "IN_PROGRESS"
            assert batch["kind"] == "file_set"
            dir_ops = batch["directory_operations"]
            assert [(d["remote_path"], d["status"]) for d in dir_ops] == [
                ("/备份", "QUEUED"),
                ("/备份/空根", "WAITING_DEPENDENCY"),
                ("/备份/空根/子空目录", "WAITING_DEPENDENCY"),
            ]
            assert dir_ops[1]["parent_operation_id"] == dir_ops[0]["id"]
            assert dir_ops[2]["parent_operation_id"] == dir_ops[1]["id"]

            # Stable engine_operations rows persisted for every directory operation
            with database.read() as conn:
                eng_ops = db.many(conn, select(db.engine_operations))
            assert len(eng_ops) == 3
            assert all(op["owner_kind"] == "directory_operation" for op in eng_ops)
            assert all(op["remote_user_id"] == "1516492853" for op in eng_ops)

            # Query single directory operation
            d0 = api.get(f"/api/v1/directory-operations/{dir_ops[0]['id']}").json()
            assert d0["remote_path"] == "/备份"
            assert d0["engine_operation"]["id"]

            # Cancel batch cancels all owned directory operations
            cancelled = _post(api, f"/batches/{receipt['batch_id']}/cancel", {})
            assert cancelled.status_code == 200, cancelled.text
            after_batch = api.get(f"/api/v1/batches/{receipt['batch_id']}").json()
            assert after_batch["status"] == "FINISHED_WITHOUT_SUCCESS"
            assert all(d["status"] == "CANCELLED" for d in after_batch["directory_operations"])
    finally:
        database.close()


def test_file_set_dependencies_and_single_file_cancel_keeps_shared_parent_dir(tmp_path, clock):
    cfg, database, service, _ = _baidu_env(tmp_path, clock)
    try:
        work_dir = tmp_path / "folder-work"
        (work_dir / "项目A").mkdir(parents=True)
        (work_dir / "项目A" / "说明.txt").write_bytes(b"hello")
        (work_dir / "项目A" / "空文件.txt").write_bytes(b"")
        manifest = {
            "version": 2,
            "work": {"id": uid(), "ready": True, "title": "文件夹上传"},
            "assets": {
                "files": [
                    {"id": "f_notes", "path": "项目A/说明.txt"},
                    {"id": "f_empty", "path": "项目A/空文件.txt"},
                ]
            },
            "upload_units": [
                {
                    "id": "u_backup",
                    "mode": "file_set",
                    "files": [
                        {"asset": "f_notes", "relative_path": "项目A/说明.txt"},
                        {"asset": "f_empty", "relative_path": "项目A/空文件.txt"},
                    ],
                    "directories": [{"id": "d_a", "relative_path": "项目A"}],
                    "targets": [
                        {
                            "platform": "baidu",
                            "account": "baidu:1516492853",
                            "enabled": True,
                            "options": {"remote_directory": "/备份", "conflict_policy": "fail"},
                        }
                    ],
                }
            ],
        }
        service.registration(uid(), Registration(directory=str(work_dir), manifest=manifest))
        _, submitted = service.submit(
            manifest["work"]["id"],
            uid(),
            Submission(directory=str(work_dir), manifest=manifest),
        )
        assert not (work_dir / "upload.yaml").exists()
        assert len(submitted["tasks"]) == 2
        assert len(submitted["directory_operations"]) == 2

        d_a = next(
            d for d in submitted["directory_operations"] if d["remote_path"] == "/备份/项目A"
        )
        t_notes = next(t for t in submitted["tasks"] if t["snapshot"]["item_key"] == "f_notes")
        t_empty = next(t for t in submitted["tasks"] if t["snapshot"]["item_key"] == "f_empty")
        # File tasks depend on d_a and wait in WAITING_DEPENDENCY (zero slot deadlock!)
        assert t_notes["status"] == "WAITING_DEPENDENCY"
        assert t_empty["status"] == "WAITING_DEPENDENCY"
        assert (
            service.task(t_notes["task_id"])["parent_directory_operation_id"]
            == d_a["directory_operation_id"]
        )

        # Cancel ONLY f_notes: sibling f_empty and shared parent dir d_a stay untouched!
        _, cancel_res = service.cancel(t_notes["task_id"], uid(), Empty())
        assert cancel_res["status"] == "CANCELLED"
        assert service.task(t_empty["task_id"])["status"] == "WAITING_DEPENDENCY"
        assert (
            service.directory_operation(d_a["directory_operation_id"])["status"]
            == "WAITING_DEPENDENCY"
        )
    finally:
        database.close()


def test_cross_batch_inflight_blocked_same_manifest_reused_and_terminal_readonly(tmp_path, clock):
    cfg, database, service, _ = _baidu_env(tmp_path, clock)
    try:
        work_dir = tmp_path / "a36-work"
        (work_dir / "项目A").mkdir(parents=True)
        (work_dir / "项目A" / "f1.txt").write_bytes(b"one")
        (work_dir / "项目A" / "f2.txt").write_bytes(b"two")
        work_id = uid()
        manifest_b1 = {
            "version": 2,
            "work": {"id": work_id, "ready": True, "title": "批次测试"},
            "assets": {"files": [{"id": "f1", "path": "项目A/f1.txt"}]},
            "upload_units": [
                {
                    "id": "u1",
                    "mode": "file_set",
                    "files": [{"asset": "f1", "relative_path": "项目A/f1.txt"}],
                    "directories": [{"id": "d_a", "relative_path": "项目A"}],
                    "targets": [
                        {
                            "platform": "baidu",
                            "account": "baidu:1516492853",
                            "enabled": True,
                            "options": {"remote_directory": "/备份", "conflict_policy": "fail"},
                        }
                    ],
                }
            ],
        }
        service.registration(uid(), Registration(directory=str(work_dir), manifest=manifest_b1))
        _, b1 = service.submit(
            work_id, uid(), Submission(directory=str(work_dir), manifest=manifest_b1)
        )
        b1_id = b1["batch_id"]

        # 1. Ordinary replay with new Idempotency-Key and identical manifest reuses B1 even in-flight
        _, replay_b1 = service.submit(
            work_id, uid(), Submission(directory=str(work_dir), manifest=manifest_b1)
        )
        assert replay_b1["batch_id"] == b1_id
        assert replay_b1["tasks"][0]["created"] is False
        assert all(d["created"] is False for d in replay_b1["directory_operations"])

        # 2. Edited manifest adding f2 while B1 items are still in-flight -> REJECTED 409 (zero half-batch!)
        manifest_b2 = {
            **manifest_b1,
            "assets": {
                "files": [
                    {"id": "f1", "path": "项目A/f1.txt"},
                    {"id": "f2", "path": "项目A/f2.txt"},
                ]
            },
            "upload_units": [
                {
                    **manifest_b1["upload_units"][0],
                    "files": [
                        {"asset": "f1", "relative_path": "项目A/f1.txt"},
                        {"asset": "f2", "relative_path": "项目A/f2.txt"},
                    ],
                }
            ],
        }
        with pytest.raises(Problem) as blocked:
            service.submit(
                work_id, uid(), Submission(directory=str(work_dir), manifest=manifest_b2)
            )
        assert blocked.value.status == 409
        assert blocked.value.code == "batch_reuse_inflight_blocked"
        with database.read() as conn:
            assert len(db.many(conn, select(db.submission_batches))) == 1
            assert len(db.many(conn, select(db.tasks))) == 1

        # 3. Mark all B1 items SUCCEEDED (definite terminal), then submit B2 -> succeeds!
        with database.transaction() as conn:
            conn.execute(
                update(db.directory_operations).values(status="SUCCEEDED", result_source="created")
            )
            conn.execute(update(db.tasks).values(status="SUCCEEDED"))

        _, b2 = service.submit(
            work_id, uid(), Submission(directory=str(work_dir), manifest=manifest_b2)
        )
        b2_id = b2["batch_id"]
        assert b2_id != b1_id
        detail_b2 = service.batch(b2_id)
        ownership_by_item = {
            (m["member_kind"], m["task_id"] or m["directory_operation_id"]): m["ownership"]
            for m in detail_b2["members"]
        }
        f1_task_id = b1["tasks"][0]["task_id"]
        f2_task = next(t for t in b2["tasks"] if t["snapshot"]["item_key"] == "f2")
        assert ownership_by_item[("task", f1_task_id)] == "referenced_terminal"
        assert ownership_by_item[("task", f2_task["task_id"])] == "owned"
        # Parent directory is already SUCCEEDED -> new file task f2 starts directly in QUEUED!
        assert f2_task["status"] == "QUEUED"

        # 4. Cancelling B2 cancels ONLY owned f2; referenced_terminal f1 & B1 remain SUCCEEDED!
        service.cancel_batch(b2_id, uid(), Empty())
        assert service.task(f2_task["task_id"])["status"] == "CANCELLED"
        assert service.task(f1_task_id)["status"] == "SUCCEEDED"
        assert service.batch(b1_id)["status"] == "SUCCEEDED"
    finally:
        database.close()


def test_scheduled_dispatch_records_directory_only_file_set_batch(tmp_path, clock):
    cfg, database, service, _ = _baidu_env(tmp_path, clock)
    try:
        parent = tmp_path / "watch-parent"
        work_dir = parent / "work-dir-only"
        (work_dir / "纯空目录").mkdir(parents=True)
        manifest = {
            "version": 2,
            "work": {"id": uid(), "ready": True, "title": "定时空目录"},
            "assets": {"files": []},
            "upload_units": [
                {
                    "id": "u_sched",
                    "mode": "file_set",
                    "files": [],
                    "directories": [{"id": "d1", "relative_path": "纯空目录"}],
                    "targets": [
                        {
                            "platform": "baidu",
                            "account": "baidu:1516492853",
                            "enabled": True,
                            "options": {"remote_directory": "/定时备份", "conflict_policy": "fail"},
                        }
                    ],
                }
            ],
        }
        save_manifest(work_dir, manifest)
        sched_svc = ScheduleService(service)
        _, created = sched_svc.create(
            uid(),
            ScheduleRequest(
                parent_directory=str(parent),
                kind="daily",
                local_time="08:00:00",
                timezone="UTC",
            ),
        )
        # Advance clock past next_fire_at
        clock.value = created["next_fire_at"] + 1
        scheduler = Scheduler(service, "worker-sched")
        run = scheduler.tick()
        assert run is not None
        detail = sched_svc.run_detail(run["id"])
        assert detail["status"] == "COMPLETED"
        assert detail["works"][0]["status"] == "DISPATCHED"
        assert detail["tasks"] == []
        assert len(detail["directory_operations"]) == 2
        assert detail["summary"]["created_directory_operations"] == 2
    finally:
        database.close()


def test_file_set_resubmit_preserves_parent_dir_cancel_skips_terminal_and_dir_resolve_events(
    tmp_path, clock
):
    cfg, database, service, _ = _baidu_env(tmp_path, clock)
    try:
        work_dir = tmp_path / "resubmit-dir-work"
        (work_dir / "项目A").mkdir(parents=True)
        (work_dir / "项目A" / "a.txt").write_bytes(b"aaa")
        work_id = uid()
        manifest = {
            "version": 2,
            "work": {"id": work_id, "ready": True, "title": "重提与人工处置"},
            "assets": {"files": [{"id": "f_a", "path": "项目A/a.txt"}]},
            "upload_units": [
                {
                    "id": "u1",
                    "mode": "file_set",
                    "files": [{"asset": "f_a", "relative_path": "项目A/a.txt"}],
                    "directories": [{"id": "d_a", "relative_path": "项目A"}],
                    "targets": [
                        {
                            "platform": "baidu",
                            "account": "baidu:1516492853",
                            "enabled": True,
                            "options": {"remote_directory": "/备份", "conflict_policy": "fail"},
                        }
                    ],
                }
            ],
        }
        save_manifest(work_dir, manifest)
        manifest_file = work_dir / "upload.yaml"
        rev = version(manifest_file.read_bytes())

        with TestClient(
            create_app(cfg, database, service),
            base_url=cfg.api_url,
            headers={"X-Upload-Platform-Client": "cli-v1"},
        ) as api:
            # Verify OpenAPI has concrete non-empty schemas on all batch/directory routes
            openapi = api.get("/openapi.json").json()
            for route, method in [
                ("/api/v1/batches/{batch_id}", "get"),
                ("/api/v1/batches/{batch_id}/cancel", "post"),
                ("/api/v1/directory-operations/{operation_id}", "get"),
                ("/api/v1/directory-operations/{operation_id}/cancel", "post"),
                ("/api/v1/directory-operations/{operation_id}/resubmit", "post"),
                ("/api/v1/directory-operations/{operation_id}/resolve", "post"),
                ("/api/v1/directory-operations/{operation_id}/events", "get"),
            ]:
                ok_status = "201" if route.endswith("/resubmit") else "200"
                schema = openapi["paths"][route][method]["responses"][ok_status]["content"][
                    "application/json"
                ]["schema"]
                assert schema and "$ref" in schema, (route, method, schema)

            # Submit via unified submissions and check owned/referenced breakdown
            sub = api.post(
                "/api/v1/submissions",
                headers={"Idempotency-Key": uid()},
                json={
                    "manifest_path": str(manifest_file),
                    "asset_root": str(work_dir),
                    "expected_version": rev,
                },
            )
            assert sub.status_code == 201, sub.text
            rc = sub.json()
            assert rc["owned_task_ids"] == rc["task_ids"]
            assert rc["referenced_task_ids"] == []
            assert rc["owned_directory_operation_ids"] == rc["directory_operation_ids"]
            assert rc["referenced_directory_operation_ids"] == []

            # Same-manifest ordinary replay keeps original batch's owned breakdown intact
            replay = api.post(
                "/api/v1/submissions",
                headers={"Idempotency-Key": uid()},
                json={
                    "manifest_path": str(manifest_file),
                    "asset_root": str(work_dir),
                    "expected_version": rev,
                },
            )
            assert replay.status_code == 201, replay.text
            assert replay.json()["batch_id"] == rc["batch_id"]
            assert replay.json()["owned_task_ids"] == rc["owned_task_ids"]
            assert replay.json()["referenced_task_ids"] == []

            # Service.preview(work_id) enriches expanded_directories
            preview = service.preview(work_id)
            assert len(preview["expanded_directories"]) == 2
            assert all(
                d["submission_action"] == "reuse_current" and d["existing_directory_operation"]
                for d in preview["expanded_directories"]
            )

            batch = api.get(f"/api/v1/batches/{rc['batch_id']}").json()
            d_root = next(d for d in batch["directory_operations"] if d["remote_path"] == "/备份")
            d_a = next(
                d for d in batch["directory_operations"] if d["remote_path"] == "/备份/项目A"
            )
            t_a_id = rc["task_ids"][0]

            # Mark d_root SUCCEEDED and d_a FAILED, task BLOCKED
            with database.transaction() as conn:
                conn.execute(
                    update(db.directory_operations)
                    .where(db.directory_operations.c.id == d_root["id"])
                    .values(status="SUCCEEDED", result_source="created")
                )
                conn.execute(
                    update(db.directory_operations)
                    .where(db.directory_operations.c.id == d_a["id"])
                    .values(status="FAILED")
                )
                conn.execute(
                    update(db.tasks).where(db.tasks.c.id == t_a_id).values(status="BLOCKED")
                )

            # 1. cancel_batch must NOT report already-terminal directory operations as cancelled!
            cb = _post(api, f"/batches/{rc['batch_id']}/cancel", {})
            assert cb.status_code == 200, cb.text
            assert cb.json()["cancelled_directory_operation_ids"] == []
            assert cb.json()["cancelled_task_ids"] == []

            # 2. Resubmitting file task while parent d_a is FAILED keeps parent link and stays BLOCKED!
            resub_blocked = _post(api, f"/tasks/{t_a_id}/resubmit", {})
            assert resub_blocked.status_code == 201, resub_blocked.text
            t_a_r2 = resub_blocked.json()["tasks"][0]
            assert t_a_r2["status"] == "BLOCKED"
            t_a_r2_detail = api.get(f"/api/v1/tasks/{t_a_r2['task_id']}").json()
            assert t_a_r2_detail["parent_directory_operation_id"] == d_a["id"]

            # 3. Single-task resubmit batch must NOT be reused as a full-manifest ordinary batch!
            # Since t_a_r2 is BLOCKED (DEFINITE) and d_a is FAILED (DEFINITE), submitting full manifest
            # creates a new batch referencing current terminal items instead of reusing the 1-task batch!
            after_resub = api.post(
                "/api/v1/submissions",
                headers={"Idempotency-Key": uid()},
                json={
                    "manifest_path": str(manifest_file),
                    "asset_root": str(work_dir),
                    "expected_version": rev,
                },
            )
            assert after_resub.status_code == 201, after_resub.text
            assert after_resub.json()["batch_id"] != resub_blocked.json()["batch_id"]
            assert after_resub.json()["batch_id"] != rc["batch_id"]

            # 4. Resubmit failed directory d_a -> new round 2 starts QUEUED (since d_root SUCCEEDED)
            d_resub = _post(api, f"/directory-operations/{d_a['id']}/resubmit", {})
            assert d_resub.status_code == 201, d_resub.text
            d_a_r2_id = d_resub.json()["directory_operation_id"]
            assert d_resub.json()["submission_round"] == 2
            assert d_resub.json()["status"] == "QUEUED"

            # 5. Simulate d_a_r2 entering UNCERTAIN with an exit-confirmed directory_attempt,
            #    then manually resolve to SUCCEEDED -> result_source='manual' and event logged!
            dir_att_id = uid()
            worker_id = uid()
            with database.transaction() as conn:
                conn.execute(
                    insert(db.workers).values(
                        id=worker_id, boot_id="boot", pid=9, heartbeat_at=clock(), status="RUNNING"
                    )
                )
                conn.execute(
                    insert(db.directory_attempts).values(
                        id=dir_att_id,
                        operation_id=d_a_r2_id,
                        attempt_number=1,
                        worker_id=worker_id,
                        status="UNCERTAIN",
                        phase="finished",
                        execution_id=uid(),
                        fence=1,
                        execution={},
                        exit_confirmed=True,
                        host_sequence=1,
                        recovery_generation=0,
                        started_at=clock(),
                        heartbeat_at=clock(),
                        ended_at=clock(),
                    )
                )
                conn.execute(
                    update(db.directory_operations)
                    .where(db.directory_operations.c.id == d_a_r2_id)
                    .values(status="UNCERTAIN", current_attempt_id=dir_att_id, version=2)
                )
            resolved = _post(
                api,
                f"/directory-operations/{d_a_r2_id}/resolve",
                {
                    "conclusion": "succeeded",
                    "reason": "网盘确认目录已创建",
                    "evidence_refs": ["baidu://fs_id/642509813012511"],
                    "expected_version": 2,
                },
            )
            assert resolved.status_code == 200, resolved.text
            assert resolved.json()["status"] == "SUCCEEDED"
            d_a_r2_detail = api.get(f"/api/v1/directory-operations/{d_a_r2_id}").json()
            assert d_a_r2_detail["result_source"] == "manual"
            ev_page = api.get(f"/api/v1/directory-operations/{d_a_r2_id}/events").json()
            assert any(e["type"] == "directory_operation.resolved" for e in ev_page["items"])

            # 6. Now resubmit file task again -> binds to d_a_r2 (SUCCEEDED) and starts in QUEUED!
            resub_ok = _post(api, f"/tasks/{t_a_r2['task_id']}/resubmit", {})
            assert resub_ok.status_code == 201, resub_ok.text
            t_a_r3 = resub_ok.json()["tasks"][0]
            assert t_a_r3["status"] == "QUEUED"
            t_a_r3_detail = api.get(f"/api/v1/tasks/{t_a_r3['task_id']}").json()
            assert t_a_r3_detail["parent_directory_operation_id"] == d_a_r2_id
    finally:
        database.close()


def test_execution_store_and_read_result_never_fall_back_to_fake_for_baidu(tmp_path, clock):
    from upload_platform.execution.leases import ExecutionStore
    from upload_platform.execution.runtime import read_result

    cfg, database, service, _ = _baidu_env(tmp_path, clock)
    try:
        work_dir = tmp_path / "exec-guard"
        work_dir.mkdir()
        (work_dir / "file.txt").write_bytes(b"hello")
        manifest = {
            "version": 2,
            "work": {"id": uid(), "ready": True, "title": "执行兜底拦截"},
            "assets": {"files": [{"id": "f1", "path": "file.txt"}]},
            "upload_units": [
                {
                    "id": "u1",
                    "mode": "file_set",
                    "files": [{"asset": "f1", "relative_path": "file.txt"}],
                    "directories": [],
                    "targets": [
                        {
                            "platform": "baidu",
                            "account": "baidu:1516492853",
                            "enabled": True,
                            "options": {"remote_directory": "/", "conflict_policy": "fail"},
                        }
                    ],
                }
            ],
        }
        service.registration(uid(), Registration(directory=str(work_dir), manifest=manifest))
        _, submitted = service.submit(
            manifest["work"]["id"],
            uid(),
            Submission(directory=str(work_dir), manifest=manifest),
        )
        assert submitted["tasks"][0]["status"] == "QUEUED"

        store = ExecutionStore(database, clock=clock)
        store.register()
        attempt = store.claim()
        assert attempt is not None

        # Attempting to finish a Baidu task with Fake HostResult or succeeded MUST be rejected!
        with pytest.raises(Problem) as exc:
            store.finish(
                attempt,
                "succeeded",
                proof="job_empty_and_host_exited",
                result={"outcome": "succeeded", "receipt": {"fake": True}},
            )
        assert exc.value.code == "platform_execution_not_implemented"

        # Clean permanent finish (no_execution_intent) succeeds without writing any fake receipt
        store.finish(
            attempt,
            "permanent",
            proof="no_execution_intent",
            error="platform_execution_not_implemented",
        )
        assert service.task(submitted["tasks"][0]["task_id"])["status"] == "FAILED"
        assert service.task(submitted["tasks"][0]["task_id"])["receipt"] is None

        # read_result refuses unknown adapter and never parses Baidu result as Fake HostResult
        fake_res_file = tmp_path / "res.json"
        fake_res_file.write_text("{}", encoding="utf-8")
        with pytest.raises(Problem) as rr_exc:
            read_result({"execution": {"adapter": "unknown", "result_path": str(fake_res_file)}})
        assert rr_exc.value.code == "unsupported_platform"
        with pytest.raises(Problem) as bd_exc:
            read_result({"execution": {"adapter": "baidu", "result_path": str(fake_res_file)}})
        assert bd_exc.value.code == "invalid_result"
    finally:
        database.close()
