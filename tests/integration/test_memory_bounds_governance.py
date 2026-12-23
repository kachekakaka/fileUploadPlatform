"""内存峰值与事件上限治理实施方案（20261221）专项集成与契约验收测试。"""

import re
import tracemalloc

from fastapi.testclient import TestClient
from sqlalchemy import event, insert, update

from upload_platform.api.app import create_app
from upload_platform.domain.core import now, uid
from upload_platform.infrastructure import database as db


def _capture_selects(database, fn):
    captured: list[str] = []

    def listener(conn, cursor, statement, params, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            captured.append(statement)

    event.listen(database.engine, "before_cursor_execute", listener)
    try:
        return fn(), captured
    finally:
        event.remove(database.engine, "before_cursor_execute", listener)


def _selects_raw_tasks_snapshot(sql: str) -> bool:
    """判断 SQL SELECT 子句是否直接整列读取 tasks.snapshot（不含仅 json_extract 提取标量字段）。"""
    match = re.match(r"^\s*SELECT\s+(.*?)\s+FROM\s+", sql, flags=re.I | re.S)
    if not match:
        return False
    select_list = match.group(1)
    # 剥除 json_extract(tasks.snapshot, ...) 调用后，若仍出现 tasks.snapshot 则说明整列读取了 JSON
    stripped = re.sub(r"json_extract\s*\([^)]*\)", "", select_list, flags=re.I)
    return bool(re.search(r"\btasks\.snapshot\b", stripped, flags=re.I))


def test_work_list_and_detail_aggregate_in_sql_without_loading_task_snapshots(database, service):
    """MEM-WORK-LIST-SNAPSHOT：作品列表与详情在 SQL 聚合任务/目录状态与合集计数，不整列读取 tasks.snapshot。"""
    at = now()
    baidu_acct = uid()
    bili_acct = uid()
    w_large = uid()
    w_bili_pending = uid()
    w_bili_attn = uid()
    w_bili_done = uid()
    w_empty = uid()
    big_padding = "P" * 24_000

    with database.transaction() as conn:
        conn.execute(
            insert(db.accounts),
            [
                dict(
                    id=baidu_acct,
                    platform="baidu",
                    reference="bdu-1",
                    display_name="Baidu1",
                    concurrency_limit=1,
                    remote_user_id="10001",
                    credential_reference="cred-bdu",
                    enabled=True,
                    version=1,
                    preferences={},
                ),
                dict(
                    id=bili_acct,
                    platform="bilibili",
                    reference="bili-1",
                    display_name="Bili1",
                    concurrency_limit=1,
                    remote_user_id="20002",
                    credential_reference="cred-bili",
                    enabled=True,
                    version=1,
                    preferences={},
                ),
            ],
        )

        # 1. 大批量百度 file_set 作品（150 个大快照任务 + 2 个目录操作）
        root_large = uid()
        unit_large = uid()
        target_large = uid()
        conn.execute(insert(db.roots).values(id=root_large, directory=r"D:\mem\large"))
        conn.execute(
            insert(db.works).values(
                id=w_large,
                root_id=root_large,
                manifest={"version": 2, "work": {"id": w_large, "title": "LargeFileSet"}},
                created_at=at,
                updated_at=at,
            )
        )
        conn.execute(
            insert(db.units).values(
                id=unit_large, work_id=w_large, logical_id="u_fs", mode="file_set", snapshot={}
            )
        )
        conn.execute(
            insert(db.targets).values(
                id=target_large,
                unit_id=unit_large,
                platform="baidu",
                account_id=baidu_acct,
                enabled=True,
                options={},
            )
        )
        ledgers_rows = []
        tasks_rows = []
        for idx in range(150):
            lid = uid()
            tid = uid()
            ledgers_rows.append(
                dict(
                    id=lid,
                    work_id=w_large,
                    unit_logical_id="u_fs",
                    mode="file_set",
                    item_key=f"f_{idx}",
                    platform="baidu",
                    account_id=baidu_acct,
                    current_task_id=None,
                    round=0,
                )
            )
            tasks_rows.append(
                dict(
                    id=tid,
                    work_id=w_large,
                    unit_id=unit_large,
                    target_id=target_large,
                    ledger_id=lid,
                    account_id=baidu_acct,
                    submission_round=1,
                    status="SUCCEEDED" if idx < 100 else "FAILED",
                    version=1,
                    snapshot={
                        "mode": "file_set",
                        "collection_name": "" if idx % 2 == 0 else None,
                        "target": {"platform": "baidu", "account_id": baidu_acct},
                        "padding": big_padding,
                    },
                    execution_type="immediate",
                    scheduled_at=at,
                    max_lateness_seconds=3600,
                    retry_policy={"max_attempts": 1, "retry_delays_seconds": []},
                    attempt_count=0,
                    next_attempt_at=at,
                    fence=0,
                    created_at=at,
                    updated_at=at,
                )
            )
        conn.execute(insert(db.ledgers), ledgers_rows)
        conn.execute(insert(db.tasks), tasks_rows)
        for row in tasks_rows:
            conn.execute(
                update(db.ledgers)
                .where(db.ledgers.c.id == row["ledger_id"])
                .values(current_task_id=row["id"], round=1)
            )
        for d_idx, d_status in enumerate(("SUCCEEDED", "BLOCKED")):
            dlid = uid()
            did = uid()
            conn.execute(
                insert(db.directory_ledgers).values(
                    id=dlid,
                    work_id=w_large,
                    unit_logical_id="u_fs",
                    directory_logical_id=f"d_{d_idx}",
                    platform="baidu",
                    account_id=baidu_acct,
                    current_operation_id=None,
                    round=0,
                )
            )
            conn.execute(
                insert(db.directory_operations).values(
                    id=did,
                    work_id=w_large,
                    unit_id=unit_large,
                    target_id=target_large,
                    ledger_id=dlid,
                    account_id=baidu_acct,
                    submission_round=1,
                    logical_id=f"d_{d_idx}",
                    remote_path=f"/backup/d_{d_idx}",
                    status=d_status,
                    version=1,
                    snapshot={"mode": "file_set", "target": {"platform": "baidu"}},
                    execution_type="immediate",
                    scheduled_at=at,
                    max_lateness_seconds=3600,
                    retry_policy={"max_attempts": 1, "retry_delays_seconds": []},
                    attempt_count=0,
                    next_attempt_at=at,
                    fence=0,
                    created_at=at,
                    updated_at=at,
                )
            )
            conn.execute(
                update(db.directory_ledgers)
                .where(db.directory_ledgers.c.id == dlid)
                .values(current_operation_id=did, round=1)
            )

        # 2. 三个 B 站带合集作品：覆盖 awaiting_upload/pending -> IN_PROGRESS、failed -> NEEDS_ATTENTION、全 joined -> SUCCEEDED
        # 并给 w_bili_done 挂一条历史轮次失败归集任务，确认历史轮次绝不污染当前汇总
        def _add_bili_work(wid: str, dir_name: str, items: list[tuple[str, str | None]]):
            rid = uid()
            unit_id = uid()
            target_id = uid()
            conn.execute(insert(db.roots).values(id=rid, directory=rf"D:\mem\{dir_name}"))
            conn.execute(
                insert(db.works).values(
                    id=wid,
                    root_id=rid,
                    manifest={"version": 1, "work": {"id": wid, "title": dir_name}},
                    created_at=at,
                    updated_at=at,
                )
            )
            conn.execute(
                insert(db.units).values(
                    id=unit_id, work_id=wid, logical_id="u_v", mode="independent", snapshot={}
                )
            )
            conn.execute(
                insert(db.targets).values(
                    id=target_id,
                    unit_id=unit_id,
                    platform="bilibili",
                    account_id=bili_acct,
                    enabled=True,
                    options={},
                )
            )
            created_tids = []
            for idx, (task_status, col_state) in enumerate(items):
                lid = uid()
                tid = uid()
                conn.execute(
                    insert(db.ledgers).values(
                        id=lid,
                        work_id=wid,
                        unit_logical_id="u_v",
                        mode="independent",
                        item_key=f"v_{idx}",
                        platform="bilibili",
                        account_id=bili_acct,
                        current_task_id=None,
                        round=0,
                    )
                )
                conn.execute(
                    insert(db.tasks).values(
                        id=tid,
                        work_id=wid,
                        unit_id=unit_id,
                        target_id=target_id,
                        ledger_id=lid,
                        account_id=bili_acct,
                        submission_round=1,
                        status=task_status,
                        version=1,
                        snapshot={
                            "mode": "independent",
                            "collection_name": "周末回放",
                            "target": {"platform": "bilibili", "account_id": bili_acct},
                        },
                        execution_type="immediate",
                        scheduled_at=at,
                        max_lateness_seconds=3600,
                        retry_policy={"max_attempts": 1, "retry_delays_seconds": []},
                        attempt_count=0,
                        next_attempt_at=at,
                        fence=0,
                        created_at=at,
                        updated_at=at,
                    )
                )
                conn.execute(
                    update(db.ledgers)
                    .where(db.ledgers.c.id == lid)
                    .values(current_task_id=tid, round=1)
                )
                if col_state is not None:
                    conn.execute(
                        insert(db.collection_jobs).values(
                            id=uid(),
                            task_id=tid,
                            account_id=bili_acct,
                            name="周末回放",
                            state=col_state,
                            due=at,
                        )
                    )
                created_tids.append((lid, unit_id, target_id, tid))
            return created_tids

        _add_bili_work(
            w_bili_pending, "bili-pending", [("SUCCEEDED", "pending"), ("SUCCEEDED", None)]
        )
        _add_bili_work(w_bili_attn, "bili-attn", [("SUCCEEDED", "joined"), ("SUCCEEDED", "failed")])
        done_rows = _add_bili_work(w_bili_done, "bili-done", [("SUCCEEDED", "joined")])
        # 插入一条未指向 current_task_id 的历史轮次任务 + failed 归集，验证不会计入当前作品汇总
        hist_lid, hist_unit, hist_target, cur_tid = done_rows[0]
        old_tid = uid()
        conn.execute(
            insert(db.tasks).values(
                id=old_tid,
                work_id=w_bili_done,
                unit_id=hist_unit,
                target_id=hist_target,
                ledger_id=hist_lid,
                account_id=bili_acct,
                submission_round=2,
                status="FAILED",
                version=1,
                snapshot={
                    "mode": "independent",
                    "collection_name": "周末回放",
                    "target": {"platform": "bilibili", "account_id": bili_acct},
                },
                execution_type="immediate",
                scheduled_at=at,
                max_lateness_seconds=3600,
                retry_policy={"max_attempts": 1, "retry_delays_seconds": []},
                attempt_count=0,
                next_attempt_at=at,
                fence=0,
                created_at=at,
                updated_at=at,
            )
        )
        conn.execute(
            insert(db.collection_jobs).values(
                id=uid(),
                task_id=old_tid,
                account_id=bili_acct,
                name="周末回放",
                state="failed",
                due=at,
            )
        )

        # 3. 未提交的空作品
        root_empty = uid()
        conn.execute(insert(db.roots).values(id=root_empty, directory=r"D:\mem\empty"))
        conn.execute(
            insert(db.works).values(
                id=w_empty,
                root_id=root_empty,
                manifest={"version": 1, "work": {"id": w_empty, "title": "Empty"}},
                created_at=at,
                updated_at=at,
            )
        )

    with TestClient(
        create_app(database.config, database, service), base_url=database.config.api_url
    ) as client:
        tracemalloc.start()
        page_resp, page_sqls = _capture_selects(
            database, lambda: client.get("/api/v1/works?limit=50")
        )
        _, page_peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        assert page_resp.status_code == 200
        assert not any(_selects_raw_tasks_snapshot(s) for s in page_sqls), page_sqls
        # 150 * 24 KiB ≈ 3.6 MiB 原始快照，SQL 侧聚合后不应将整列快照搬入 Python 内存
        assert page_peak < 1_500_000, f"work_page peak too high: {page_peak} bytes"

        by_id = {item["id"]: item for item in page_resp.json()["items"]}
        assert by_id[w_large]["status"] == "PARTIAL_SUCCESS"
        assert by_id[w_large]["counts"] == {"SUCCEEDED": 101, "FAILED": 50, "BLOCKED": 1}
        assert "collection_counts" not in by_id[w_large]

        assert by_id[w_bili_pending]["status"] == "IN_PROGRESS"
        assert by_id[w_bili_pending]["counts"] == {"SUCCEEDED": 2}
        assert by_id[w_bili_pending]["collection_counts"] == {"pending": 1, "awaiting_upload": 1}

        assert by_id[w_bili_attn]["status"] == "NEEDS_ATTENTION"
        assert by_id[w_bili_attn]["collection_counts"] == {"joined": 1, "failed": 1}

        assert by_id[w_bili_done]["status"] == "SUCCEEDED"
        assert by_id[w_bili_done]["counts"] == {"SUCCEEDED": 1}
        assert by_id[w_bili_done]["collection_counts"] == {"joined": 1}

        assert by_id[w_empty]["status"] == "NOT_SUBMITTED"
        assert by_id[w_empty]["counts"] == {}
        assert "collection_counts" not in by_id[w_empty]

        # 单作品详情接口同样不得整列拉取 tasks.snapshot，且返回与列表项完全一致
        for wid in (w_large, w_bili_pending, w_bili_attn, w_bili_done, w_empty):
            detail_resp, detail_sqls = _capture_selects(
                database, lambda w=wid: client.get(f"/api/v1/works/{w}")
            )
            assert detail_resp.status_code == 200
            assert not any(_selects_raw_tasks_snapshot(s) for s in detail_sqls), detail_sqls
            assert detail_resp.json() == by_id[wid]


def test_manifest_size_limit_is_configurable_unified_and_capped(
    tmp_path, clock, monkeypatch, work_factory
):
    """MEM-SCHEDULE-YAML-LIMIT：默认 5 MiB、硬天花板 16 MiB、四入口统一限长、UTF-8 BOM 与 release.json 透传。"""
    import json

    import pytest
    import yaml

    from upload_platform.application.contracts import Registration, ScheduleRequest
    from upload_platform.application.service import Service
    from upload_platform.application.submissions import SubmissionPaths, UnifiedSubmissions
    from upload_platform.config import (
        Config,
        DEFAULT_MAX_MANIFEST_BYTES,
        MAX_MANIFEST_BYTES_CEILING,
    )
    from upload_platform.domain.core import Problem
    from upload_platform.infrastructure import files as files_mod
    from upload_platform.infrastructure.database import Database
    from upload_platform.portable import Portable, process_env
    from upload_platform.scheduling.runtime import ScheduleService, Scheduler

    assert DEFAULT_MAX_MANIFEST_BYTES == 5 * 1024 * 1024
    assert MAX_MANIFEST_BYTES_CEILING == 16 * 1024 * 1024

    # 1. Config 默认值、合法值、环境变量及越界 fail-closed 拦截
    default_cfg = Config(tmp_path / "cfg-default")
    assert default_cfg.max_manifest_bytes == 5 * 1024 * 1024
    assert Config(tmp_path / "cfg-max", max_manifest_bytes=16 * 1024 * 1024).max_manifest_bytes == (
        16 * 1024 * 1024
    )
    for bad in (0, -1, True, 16 * 1024 * 1024 + 1, "1024"):
        with pytest.raises(Problem) as exc:
            Config(tmp_path / "cfg-bad", max_manifest_bytes=bad)
        assert exc.value.code == "configuration"

    cfg_file = tmp_path / "cfg-manifest.json"
    cfg_file.write_text(
        json.dumps({"data_dir": str(tmp_path / "cfg-env"), "max_manifest_bytes": 2 * 1024 * 1024}),
        encoding="utf-8",
    )
    assert Config.from_file(cfg_file).max_manifest_bytes == 2 * 1024 * 1024
    cfg_file.write_text(
        json.dumps(
            {"data_dir": str(tmp_path / "cfg-env"), "max_manifest_bytes": 16 * 1024 * 1024 + 1}
        ),
        encoding="utf-8",
    )
    with pytest.raises(Problem) as exc_cfg:
        Config.from_file(cfg_file)
    assert exc_cfg.value.code == "configuration"
    cfg_file.write_text(
        json.dumps({"data_dir": str(tmp_path / "cfg-env"), "max_manifest_bytes": "not-an-int"}),
        encoding="utf-8",
    )
    with pytest.raises(Problem) as exc_bad_cfg:
        Config.from_file(cfg_file)
    assert exc_bad_cfg.value.code == "configuration"

    # 2. 默认 5 MiB 下，超过旧 1 MiB 上限且带 UTF-8 BOM 的合法清单可被全部入口正常读取
    bom_dir, bom_manifest = work_factory(directory=tmp_path / "bom-1.2mb")
    bom_yaml = yaml.safe_dump(bom_manifest, allow_unicode=True, sort_keys=False)
    # 末尾追加注释使文件体量达到 ~1.2 MiB（仍远小于 5 MiB 默认值）
    padded_bom = ("\ufeff" + bom_yaml + "\n# " + ("a" * (1200 * 1024)) + "\n").encode("utf-8")
    assert len(padded_bom) > 1024 * 1024
    (bom_dir / "upload.yaml").write_bytes(padded_bom)

    db_default = Database(Config(tmp_path / "rt-default"))
    db_default.initialize()
    try:
        svc_default = Service(db_default, clock)
        unified_default = UnifiedSubmissions(svc_default)
        preview = unified_default.preview(
            SubmissionPaths(manifest_path=str(bom_dir / "upload.yaml"), asset_root=str(bom_dir))
        )
        assert preview["work_id"] == bom_manifest["work"]["id"]
        assert files_mod.read_manifest(str(bom_dir))["work"]["id"] == bom_manifest["work"]["id"]
    finally:
        db_default.close()

    # 3. 调低配置上限至 4096 字节后，四处入口一致拦截超限清单，且周期扫描只隔离失败单目录
    small_limit = 4096
    small_cfg = Config(tmp_path / "rt-small", max_manifest_bytes=small_limit)
    db_small = Database(small_cfg)
    db_small.initialize()
    try:
        svc_small = Service(db_small, clock)
        unified_small = UnifiedSubmissions(svc_small)
        parent = tmp_path / "scheduled-parent"
        parent.mkdir()
        ok_dir, ok_manifest = work_factory(directory=parent / "a-ok")
        big_dir, big_manifest = work_factory(directory=parent / "b-oversized")
        # 登记旧式无 manifest_path 作品，再把磁盘上的 upload.yaml 撑到超限，验证 current_description 拦截
        svc_small.registration(uid(), Registration(directory=str(big_dir), manifest=big_manifest))
        big_raw = (
            yaml.safe_dump(big_manifest, allow_unicode=True, sort_keys=False)
            + "\n# "
            + ("z" * 5000)
            + "\n"
        ).encode("utf-8")
        assert len(big_raw) > small_limit
        (big_dir / "upload.yaml").write_bytes(big_raw)

        # (a) 统一预览入口拦截
        with pytest.raises(Problem) as p_err:
            unified_small.preview(
                SubmissionPaths(manifest_path=str(big_dir / "upload.yaml"), asset_root=str(big_dir))
            )
        assert p_err.value.code == "invalid_manifest"

        # (b) 旧式按目录直接预览入口拦截
        with pytest.raises(Problem) as legacy_err:
            svc_small.preview(big_manifest["work"]["id"])
        assert legacy_err.value.code == "invalid_manifest"

        # (c) 离线 work prepare 入口显式传入 max_bytes 上限拦截
        with pytest.raises(Problem) as prep_err:
            files_mod.prepare(str(big_dir), max_bytes=small_limit)
        assert prep_err.value.code == "invalid_manifest"

        # (d) 定时周期扫描：超限目录记 ERROR，同轮正常目录照常派发
        sched_svc = ScheduleService(svc_small)
        _, sched = sched_svc.create(
            uid(),
            ScheduleRequest(
                parent_directory=str(parent),
                kind="daily",
                local_time="00:05:00",
                timezone="UTC",
            ),
        )
        clock.value = sched["next_fire_at"] + 1
        scheduler = Scheduler(svc_small, owner="sched-worker")
        run = scheduler.tick()
        assert run is not None
        detail = sched_svc.run_detail(run["id"])
        assert detail["status"] == "COMPLETED_WITH_ERRORS"
        by_dir = {w["directory"]: w for w in detail["works"]}
        assert by_dir[str(ok_dir.resolve())]["status"] == "DISPATCHED"
        assert by_dir[str(big_dir.resolve())]["status"] == "ERROR"
        assert by_dir[str(big_dir.resolve())]["error"]["code"] == "invalid_manifest"
    finally:
        db_small.close()

    # 4. 便携包 release.json 可选 max_manifest_bytes 校验、runtime-config.json 落盘与 process_env 零业务变量
    bundle = tmp_path / "portable-bundle"
    bundle.mkdir()
    portable = Portable(bundle, tmp_path / "portable-home")
    pdata = tmp_path / "pdata"
    pdata.mkdir()
    bili_caps = bundle / "engines" / "bue-1" / "capabilities.json"
    bili_caps.parent.mkdir(parents=True)
    bili_caps.write_text(
        json.dumps({"protocol_version": 1, "engine_build_id": "bue-1", "submit_api": "web"}),
        encoding="utf-8",
    )
    bili_exe = bundle / "engines" / "bue-1" / "bilibili-upload-engine.exe"
    bili_exe.write_bytes(b"MZ")
    (pdata / "engine.json").write_text(
        json.dumps(
            {
                "executable": str(bili_exe),
                "build_id": "bue-1",
                "capabilities_file": str(bili_caps),
                "state_root": str(pdata / "bilibili-private"),
            }
        ),
        encoding="utf-8",
    )

    (bundle / "release.json").write_text(
        json.dumps({"release": "test-1", "engine_build_id": "bue-1"}), encoding="utf-8"
    )
    info_default = portable.bundle_declarations()
    assert info_default["max_manifest_bytes"] is None
    default_cfg_path = portable._write_runtime_config(pdata, info_default)
    assert Config.from_file(default_cfg_path).max_manifest_bytes == DEFAULT_MAX_MANIFEST_BYTES
    clean_env = process_env()
    assert not any(k.upper().startswith("UPLOAD_PLATFORM_") for k in clean_env)

    custom_limit = 8 * 1024 * 1024
    (bundle / "release.json").write_text(
        json.dumps(
            {"release": "test-2", "engine_build_id": "bue-1", "max_manifest_bytes": custom_limit}
        ),
        encoding="utf-8",
    )
    info_custom = portable.bundle_declarations()
    assert info_custom["max_manifest_bytes"] == custom_limit
    custom_cfg_path = portable._write_runtime_config(pdata, info_custom)
    assert Config.from_file(custom_cfg_path).max_manifest_bytes == custom_limit

    for bad_rel_val in (None, 0, -100, True, 16 * 1024 * 1024 + 1, "8388608"):
        (bundle / "release.json").write_text(
            json.dumps(
                {
                    "release": "test-bad",
                    "engine_build_id": "bue-1",
                    "max_manifest_bytes": bad_rel_val,
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(Problem) as rel_err:
            portable.bundle_declarations()
        assert rel_err.value.code == "portable_release"


def _seed_baidu_task_for_progress(database, at):
    acct_id = uid()
    wid = uid()
    rid = uid()
    unit_id = uid()
    target_id = uid()
    lid = uid()
    tid = uid()
    op_id = uid()
    with database.transaction() as conn:
        conn.execute(
            insert(db.accounts).values(
                id=acct_id,
                platform="baidu",
                reference="bdu-prog",
                display_name="BaiduProg",
                concurrency_limit=1,
                remote_user_id="10001",
                credential_reference="cred-bdu",
                enabled=True,
                version=1,
                preferences={},
            )
        )
        conn.execute(insert(db.roots).values(id=rid, directory=rf"D:\mem\p-{wid[:8]}"))
        conn.execute(
            insert(db.works).values(
                id=wid,
                root_id=rid,
                manifest={"version": 2, "work": {"id": wid, "title": "BigUpload"}},
                created_at=at,
                updated_at=at,
            )
        )
        conn.execute(
            insert(db.units).values(
                id=unit_id, work_id=wid, logical_id="u1", mode="file_set", snapshot={}
            )
        )
        conn.execute(
            insert(db.targets).values(
                id=target_id,
                unit_id=unit_id,
                platform="baidu",
                account_id=acct_id,
                enabled=True,
                options={},
            )
        )
        conn.execute(
            insert(db.ledgers).values(
                id=lid,
                work_id=wid,
                unit_logical_id="u1",
                mode="file_set",
                item_key="f1",
                platform="baidu",
                account_id=acct_id,
                current_task_id=None,
                round=0,
            )
        )
        conn.execute(
            insert(db.tasks).values(
                id=tid,
                work_id=wid,
                unit_id=unit_id,
                target_id=target_id,
                ledger_id=lid,
                account_id=acct_id,
                submission_round=1,
                status="QUEUED",
                version=1,
                snapshot={
                    "mode": "file_set",
                    "remote_path": "/backup/big.bin",
                    "target": {"platform": "baidu", "account_id": acct_id},
                },
                execution_type="immediate",
                scheduled_at=at,
                max_lateness_seconds=3600,
                retry_policy={"max_attempts": 1, "retry_delays_seconds": []},
                attempt_count=0,
                next_attempt_at=at,
                fence=0,
                created_at=at,
                updated_at=at,
            )
        )
        conn.execute(
            update(db.ledgers).where(db.ledgers.c.id == lid).values(current_task_id=tid, round=1)
        )
        conn.execute(
            insert(db.engine_operations).values(
                id=op_id,
                platform="baidu",
                owner_kind="task",
                task_id=tid,
                submission_round=1,
                account_id=acct_id,
                remote_user_id="10001",
                input_digest="a" * 64,
                frozen_input={},
                created_at=at,
                updated_at=at,
            )
        )
    return tid, op_id


def test_baidu_long_chunk_progress_bounds_observed_events_and_throttles_db_events(database, clock):
    """MEM-PROGRESS-EVENT-BOUND（百度）：observed_events 常数级、意图/终态校验无损、旧分片倒退拦截、events 节流。"""
    import pytest
    from sqlalchemy import select

    from upload_platform.adapters.baidu.protocol import (
        BaiduIdentity,
        BaiduMessage,
        verify_result,
    )
    from upload_platform.adapters.baidu.runtime import _has_uncleared_finalize_intent
    from upload_platform.domain.core import Problem
    from upload_platform.execution.leases import ExecutionStore

    tid, op_id = _seed_baidu_task_for_progress(database, clock())
    store = ExecutionStore(database, worker_id="w-prog", clock=clock)
    store.register()
    attempt = store.claim()
    assert attempt is not None
    execution = {
        "adapter": "baidu",
        "operation_id": op_id,
        "engine_build_id": "bdu-1",
        "expected_uid": "10001",
        "remote_path": "/backup/big.bin",
    }
    assert store.starting(attempt, execution)
    ident = BaiduIdentity(
        protocol_version=1,
        platform="baidu",
        owner_kind="task",
        owner_id=tid,
        attempt_id=attempt["id"],
        execution_id=attempt["execution_id"],
        generation=attempt["fence"],
        operation_id=op_id,
        expected_uid="10001",
    )

    history: list[dict] = []

    def emit(seq: int, phase: str, details: dict | None = None):
        msg = BaiduMessage(
            identity=ident,
            engine_build_id="bdu-1",
            type="progress",
            sequence=seq,
            phase=phase,
            at=clock(),
            details=details,
        )
        history.append(msg.model_dump())
        if phase == "accepted":
            store.baidu_accepted(attempt, msg)
        else:
            store.baidu_event(attempt, msg)
        return msg

    emit(1, "accepted", {"already_accepted": False, "op_state": "accepted"})
    assert store.baidu_permit(attempt)

    seq = 1
    total_chunks = 200
    # 1. hashing 200 片（每片 0.2s -> 40s，触发 5% 里程碑）
    for c in range(1, total_chunks + 1):
        seq += 1
        clock.value += 0.2
        if c % 5 == 0:
            store.heartbeat(attempt)
        emit(
            seq, "hashing", {"completed_chunks": c, "total_chunks": total_chunks, "file_size": 800}
        )

    # 2. precreate_intent -> 检查未清理意图为 True
    seq += 1
    clock.value += 0.2
    precreate_msg = emit(
        seq,
        "precreate_intent",
        {"completed_chunks": 0, "total_chunks": total_chunks, "file_size": 800},
    )
    with database.read() as conn:
        mid_attempt = db.get(conn, db.attempts, attempt["id"])
    assert _has_uncleared_finalize_intent(mid_attempt) is True

    # 3. uploading_chunks：先慢传 3 片（每片耗时 12s，期间正常续租心跳，触发时间里程碑），再快速传完剩余片（0.1s/片 触发 5% 里程碑）
    for c in range(1, total_chunks + 1):
        seq += 1
        if c <= 3:
            for _ in range(12):
                clock.value += 1.0
                store.heartbeat(attempt)
        else:
            clock.value += 0.1
            if c % 5 == 0:
                store.heartbeat(attempt)
        emit(
            seq,
            "uploading_chunks",
            {"completed_chunks": c, "total_chunks": total_chunks, "file_size": 800},
        )
        if c == 1:
            with database.read() as conn:
                after_chunk1 = db.get(conn, db.attempts, attempt["id"])
            assert _has_uncleared_finalize_intent(after_chunk1) is False

    # 4. 被顶掉的旧分片序号若重发 -> 直接按序号倒退报 409 host_sequence
    evicted_chunk_msg = BaiduMessage.model_validate(history[10])  # 早期的 hashing 序号
    with pytest.raises(Problem) as back_err:
        store.baidu_event(attempt, evicted_chunk_msg)
    assert back_err.value.code == "host_sequence"
    assert back_err.value.status == 409

    # 保留的关键阶段重发同内容幂等、不同内容报冲突
    store.baidu_event(attempt, precreate_msg)
    tampered_precreate = precreate_msg.model_copy(update={"at": precreate_msg.at + 1})
    with pytest.raises(Problem) as conflict_err:
        store.baidu_event(attempt, tampered_precreate)
    assert conflict_err.value.code == "host_sequence"

    # 5. create_intent -> 意图再次为 True，随后 finished
    seq += 1
    clock.value += 0.2
    emit(
        seq,
        "create_intent",
        {"completed_chunks": total_chunks, "total_chunks": total_chunks, "file_size": 800},
    )
    with database.read() as conn:
        commit_attempt = db.get(conn, db.attempts, attempt["id"])
    assert _has_uncleared_finalize_intent(commit_attempt) is True

    seq += 1
    clock.value += 0.2
    emit(seq, "finished", {"outcome": "succeeded", "submission_state": "accepted"})

    with database.read() as conn:
        final_attempt = db.get(conn, db.attempts, attempt["id"])
        ev_rows = db.many(
            conn,
            select(db.events)
            .where(db.events.c.task_id == tid, db.events.c.type == "engine.progress")
            .order_by(db.events.c.sequence),
        )

    observed = final_attempt["execution"]["observed_events"]
    # 常数级：accepted + 最新 hashing + precreate_intent + 最新 uploading_chunks + create_intent + finished = 6 条
    assert len(observed) == 6, observed.keys()
    phases_kept = {item["phase"] for item in observed.values()}
    assert phases_kept == {
        "accepted",
        "hashing",
        "precreate_intent",
        "uploading_chunks",
        "create_intent",
        "finished",
    }

    # db.events 中关键阶段 100% 保留，高频分片大幅节流且首尾片必在
    hashing_ev = [e for e in ev_rows if e["payload"]["phase"] == "hashing"]
    upload_ev = [e for e in ev_rows if e["payload"]["phase"] == "uploading_chunks"]
    assert 15 <= len(hashing_ev) <= 30, len(hashing_ev)
    assert hashing_ev[0]["payload"]["details"]["completed_chunks"] == 1
    assert hashing_ev[-1]["payload"]["details"]["completed_chunks"] == total_chunks
    assert 15 <= len(upload_ev) <= 35, len(upload_ev)
    assert upload_ev[0]["payload"]["details"]["completed_chunks"] == 1
    # 慢网速前 3 片间隔 12s 均应因时间里程碑 >= 10s 落盘
    assert [e["payload"]["details"]["completed_chunks"] for e in upload_ev[:3]] == [1, 2, 3]
    assert upload_ev[-1]["payload"]["details"]["completed_chunks"] == total_chunks
    key_ev_phases = {e["payload"]["phase"] for e in ev_rows}
    assert {"precreate_intent", "create_intent", "finished"} <= key_ev_phases

    # 终态 verify_result 校验：完整 history 通过；篡改留存的 precreate_intent 或最新分片被拒
    result_payload = {
        "identity": ident.model_dump(),
        "engine_build_id": "bdu-1",
        "type": "result",
        "sequence": seq + 1,
        "verified_uid": "10001",
        "outcome": "succeeded",
        "submission_state": "accepted",
        "error": None,
        "receipt": {
            "owner_kind": "task",
            "operation_id": op_id,
            "verified_uid": "10001",
            "remote_fs_id": "999888",
            "remote_path": "/backup/big.bin",
            "source": "create",
        },
        "history": history,
    }
    verified = verify_result(result_payload, "task", final_attempt, op_id)
    assert verified.outcome == "succeeded"

    bad_history = [dict(item) for item in history]
    bad_history[precreate_msg.sequence - 1] = {
        **bad_history[precreate_msg.sequence - 1],
        "at": precreate_msg.at + 99,
    }
    with pytest.raises(Problem) as bad_res:
        verify_result({**result_payload, "history": bad_history}, "task", final_attempt, op_id)
    assert bad_res.value.code == "invalid_result"


def test_bilibili_uploading_throttled_while_601_and_key_phases_preserved(database, clock):
    """MEM-PROGRESS-EVENT-BOUND（B 站）：uploading 收敛且按 10s 节流，submit_response(601) 完整保留。"""
    from sqlalchemy import select

    from upload_platform.adapters.bilibili.protocol import (
        Identity,
        Message,
        verify_result,
    )
    from upload_platform.execution.leases import ExecutionStore

    at = clock()
    acct_id = uid()
    wid = uid()
    rid = uid()
    unit_id = uid()
    target_id = uid()
    lid = uid()
    tid = uid()
    with database.transaction() as conn:
        conn.execute(
            insert(db.accounts).values(
                id=acct_id,
                platform="bilibili",
                reference="bili-601",
                display_name="Bili601",
                concurrency_limit=1,
                remote_user_id="30003",
                credential_reference="cred-bili",
                enabled=True,
                version=1,
                preferences={},
            )
        )
        conn.execute(insert(db.roots).values(id=rid, directory=r"D:\mem\bili601"))
        conn.execute(
            insert(db.works).values(
                id=wid,
                root_id=rid,
                manifest={"version": 1, "work": {"id": wid, "title": "Bili601"}},
                created_at=at,
                updated_at=at,
            )
        )
        conn.execute(
            insert(db.units).values(
                id=unit_id, work_id=wid, logical_id="u1", mode="multipart", snapshot={}
            )
        )
        conn.execute(
            insert(db.targets).values(
                id=target_id,
                unit_id=unit_id,
                platform="bilibili",
                account_id=acct_id,
                enabled=True,
                options={},
            )
        )
        conn.execute(
            insert(db.ledgers).values(
                id=lid,
                work_id=wid,
                unit_logical_id="u1",
                mode="multipart",
                item_key="main",
                platform="bilibili",
                account_id=acct_id,
                current_task_id=None,
                round=0,
            )
        )
        conn.execute(
            insert(db.tasks).values(
                id=tid,
                work_id=wid,
                unit_id=unit_id,
                target_id=target_id,
                ledger_id=lid,
                account_id=acct_id,
                submission_round=1,
                status="QUEUED",
                version=1,
                snapshot={
                    "mode": "multipart",
                    "target": {"platform": "bilibili", "account_id": acct_id},
                },
                execution_type="immediate",
                scheduled_at=at,
                max_lateness_seconds=3600,
                retry_policy={"max_attempts": 1, "retry_delays_seconds": []},
                attempt_count=0,
                next_attempt_at=at,
                fence=0,
                created_at=at,
                updated_at=at,
            )
        )
        conn.execute(
            update(db.ledgers).where(db.ledgers.c.id == lid).values(current_task_id=tid, round=1)
        )

    store = ExecutionStore(database, worker_id="w-bili", clock=clock)
    store.register()
    attempt = store.claim()
    assert attempt is not None
    assert store.starting(
        attempt,
        {"adapter": "bilibili", "engine_build_id": "bue-1", "expected_mid": "30003"},
    )
    ident = Identity(
        protocol_version=1,
        platform="bilibili",
        task_id=tid,
        attempt_id=attempt["id"],
        execution_id=attempt["execution_id"],
        generation=attempt["fence"],
        expected_mid="30003",
    )
    store.bilibili_hello(
        attempt,
        Message(identity=ident, engine_build_id="bue-1", type="hello", sequence=0),
    )
    assert store.handoff(attempt)

    history = []

    def emit(seq: int, phase: str, details: dict, *, verified_mid: str | None = "30003"):
        msg = Message(
            identity=ident,
            engine_build_id="bue-1",
            type="progress",
            sequence=seq,
            phase=phase,
            at=clock(),
            verified_mid=verified_mid,
            details=details,
        )
        history.append(msg.model_dump())
        store.bilibili_event(attempt, msg)

    emit(1, "request_accepted", {}, verified_mid=None)
    seq = 1
    # 50 次 uploading，每次间隔 0.5s（共 25s -> 应只落 ~3 条 engine.progress）
    for i in range(50):
        seq += 1
        clock.value += 0.5
        if i % 2 == 0:
            store.heartbeat(attempt)
        emit(seq, "uploading", {"parts": i + 1})
    seq += 1
    clock.value += 0.5
    store.heartbeat(attempt)
    emit(seq, "waiting_submit", {})
    seq += 1
    clock.value += 0.5
    store.heartbeat(attempt)
    emit(seq, "submit_intent", {"submit_api": "web", "studio": "member", "video_keys": ["k1"]})
    seq += 1
    clock.value += 0.5
    store.heartbeat(attempt)
    emit(
        seq,
        "submit_response",
        {"code": 601, "aid": None, "bvid": None, "video_keys": ["k1"]},
    )
    seq += 1
    clock.value += 0.5
    store.heartbeat(attempt)
    emit(
        seq, "finished", {"outcome": "uncertain", "submission_state": "unknown"}, verified_mid=None
    )

    with database.read() as conn:
        final_attempt = db.get(conn, db.attempts, attempt["id"])
        ev_rows = db.many(
            conn,
            select(db.events)
            .where(db.events.c.task_id == tid, db.events.c.type == "engine.progress")
            .order_by(db.events.c.sequence),
        )

    observed = final_attempt["execution"]["observed_events"]
    assert len(observed) == 6
    assert any(
        item["phase"] == "submit_response" and item["details"]["code"] == 601
        for item in observed.values()
    )
    upload_ev = [e for e in ev_rows if e["payload"]["phase"] == "uploading"]
    assert 2 <= len(upload_ev) <= 4, len(upload_ev)
    assert {
        "request_accepted",
        "waiting_submit",
        "submit_intent",
        "submit_response",
        "finished",
    } <= {e["payload"]["phase"] for e in ev_rows}

    # 含 50 次重复 uploading 与 601 的完整 history 必须直接通过终态 verify_result 校验
    parsed = verify_result(
        {
            "identity": ident.model_dump(),
            "engine_build_id": "bue-1",
            "type": "result",
            "sequence": len(history) + 1,
            "verified_mid": "30003",
            "outcome": "uncertain",
            "submission_state": "unknown",
            "error": {"code": "SUBMIT_UNCERTAIN"},
            "receipt": None,
            "history": history,
        },
        final_attempt,
    )
    assert parsed.outcome == "uncertain"


def test_supervised_baidu_subprocess_long_chunks_bounds_events_and_crash_recovery(
    tmp_path,
):
    """接缝 1（受监督真实子进程）：百度子进程连续上报 500+500=1,000 片进度端到端成功，另验崩溃中断后失联意图判定与恢复。"""
    import json
    from pathlib import Path
    import sys

    from sqlalchemy import select

    from upload_platform.adapters.baidu.config import BaiduEngineConfig
    from upload_platform.adapters.baidu.runtime import _has_uncleared_finalize_intent
    from upload_platform.application.contracts import Submission
    from upload_platform.application.service import Service
    from upload_platform.config import Config
    from upload_platform.execution.leases import ExecutionStore
    from upload_platform.execution.runtime import Supervisor
    from upload_platform.infrastructure.database import Database

    # 支持成功跑完 1,000 片或中途崩溃（由目标文件名控制模式）的受监督模拟子进程脚本
    stub = tmp_path / "baidu_chunk_stub.py"
    stub.write_text(
        """
import argparse, json, sys, time
from pathlib import Path

p = argparse.ArgumentParser()
p.add_argument("cmd")
p.add_argument("--identity-json")
p.add_argument("--operation-id")
p.add_argument("--result-path")
args, _ = p.parse_known_args()
build_id = "bdu-subproc-fixture"
if args.cmd == "inspect-operation":
    Path(args.result_path).write_text(
        json.dumps(
            {
                "protocol_version": 1,
                "engine_build_id": build_id,
                "operation_id": args.operation_id,
                "found": True,
                "operation": {"state": "running"},
                "upload_checkpoint": {"finalize_intent": False},
            }
        ),
        encoding="utf-8",
    )
    sys.exit(0)
ident = json.loads(args.identity_json)
uid = ident["expected_uid"]

def send(obj):
    print(json.dumps(obj, ensure_ascii=False), flush=True)

send({"identity": ident, "engine_build_id": build_id, "type": "hello", "sequence": 0, "at": time.time()})
acc = json.loads(sys.stdin.readline())
assert acc["type"] == "accept"
op_id = ident["operation_id"]
remote_path = acc["remote_path"]
res_path = Path(acc["result_path"])
history = []
seq = 0

def progress(phase, details):
    global seq
    seq += 1
    msg = {
        "identity": ident,
        "engine_build_id": build_id,
        "type": "progress",
        "sequence": seq,
        "phase": phase,
        "at": time.time(),
        "details": details,
    }
    history.append(msg)
    send(msg)

progress("accepted", {"already_accepted": False, "op_state": "accepted"})
permit_cmd = json.loads(sys.stdin.readline())
assert permit_cmd["type"] == "permit"

if remote_path.endswith("crash_mid_chunks.bin"):
    total = 200
    progress("precreate_intent", {"completed_chunks": 0, "total_chunks": total, "file_size": 800})
    for c in range(1, 60):
        progress("uploading_chunks", {"completed_chunks": c, "total_chunks": total, "file_size": 800})
    # 模拟在分片上传阶段子进程异常崩溃退出（不写 result.json）
    sys.exit(99)

if remote_path.endswith("crash_at_create.bin"):
    total = 50
    progress("precreate_intent", {"completed_chunks": 0, "total_chunks": total, "file_size": 800})
    for c in range(1, total + 1):
        progress("uploading_chunks", {"completed_chunks": c, "total_chunks": total, "file_size": 800})
    progress("create_intent", {"completed_chunks": total, "total_chunks": total, "file_size": 800})
    # 模拟在 create_intent 落盘后异常崩溃退出（不写 result.json）
    sys.exit(98)

total = 200
for c in range(1, total + 1):
    progress("hashing", {"completed_chunks": c, "total_chunks": total, "file_size": 2000})
    if c % 50 == 0:
        time.sleep(0.8)
progress("precreate_intent", {"completed_chunks": 0, "total_chunks": total, "file_size": 2000})
for c in range(1, total + 1):
    progress("uploading_chunks", {"completed_chunks": c, "total_chunks": total, "file_size": 2000})
    if c % 50 == 0:
        time.sleep(0.8)
progress("create_intent", {"completed_chunks": total, "total_chunks": total, "file_size": 2000})
progress("finished", {"outcome": "succeeded", "submission_state": "accepted"})

res_path.write_text(
    json.dumps(
        {
            "identity": ident,
            "engine_build_id": build_id,
            "type": "result",
            "sequence": seq + 1,
            "verified_uid": uid,
            "outcome": "succeeded",
            "submission_state": "accepted",
            "error": None,
            "receipt": {
                "owner_kind": "task",
                "operation_id": op_id,
                "verified_uid": uid,
                "remote_fs_id": "123456789",
                "remote_path": remote_path,
                "source": "create",
            },
            "history": history,
        },
        ensure_ascii=False,
    ),
    encoding="utf-8",
)
send(
    {
        "identity": ident,
        "engine_build_id": build_id,
        "type": "result",
        "sequence": seq + 1,
        "result_path": str(res_path),
    }
)
""".strip()
        + "\n",
        encoding="utf-8",
    )

    caps_file = tmp_path / "baidu-caps.json"
    caps_file.write_text(
        json.dumps(
            {
                "engine_build_id": "bdu-subproc-fixture",
                "protocol_version": 1,
                "chunk_concurrency": 1,
                "supervised_exec": True,
                "implemented_empty_dir": True,
                "implemented_zero_byte": True,
                "implemented_conflict_fail": True,
                "fixture_mode": True,
            }
        ),
        encoding="utf-8",
    )
    baidu_cfg = BaiduEngineConfig(
        Path(sys.executable),
        "bdu-subproc-fixture",
        tmp_path / "baidu-state",
        caps_file,
        True,
        (str(stub),),
    )
    cfg = Config(
        tmp_path / "rt-subproc",
        heartbeat_seconds=2,
        lease_seconds=10,
        handshake_timeout=10,
        cancel_timeout=5,
        execution_timeout=60,
        poll_seconds=0.05,
        baidu=baidu_cfg,
    )
    database = Database(cfg)
    database.initialize()
    try:
        svc = Service(database)
        acct_id = uid()
        cred_file = tmp_path / "baidu-state" / "cred.json"
        cred_file.parent.mkdir(parents=True, exist_ok=True)
        cred_file.write_text('{"uid": "88888"}', encoding="utf-8")
        with database.transaction() as conn:
            conn.execute(
                insert(db.accounts).values(
                    id=acct_id,
                    platform="baidu",
                    reference="bdu-sub",
                    display_name="SubProc",
                    concurrency_limit=1,
                    remote_user_id="88888",
                    credential_reference=str(cred_file),
                    enabled=True,
                    version=1,
                    preferences={},
                )
            )
        src_dir = tmp_path / "src-sub"
        src_dir.mkdir()
        (src_dir / "movie.bin").write_bytes(b"synthetic-bytes")
        (src_dir / "crash_mid_chunks.bin").write_bytes(b"crash-bytes")
        (src_dir / "crash_at_create.bin").write_bytes(b"create-crash-bytes")

        def _submit_file(filename: str) -> str:
            wid = uid()
            manifest = {
                "version": 2,
                "work": {"id": wid, "ready": True, "title": filename},
                "assets": {"files": [{"id": "f1", "path": filename}]},
                "upload_units": [
                    {
                        "id": "u1",
                        "mode": "file_set",
                        "files": [{"asset": "f1", "relative_path": filename}],
                        "directories": [],
                        "targets": [
                            {
                                "platform": "baidu",
                                "account": acct_id,
                                "enabled": True,
                                "options": {
                                    "remote_directory": "/",
                                    "conflict_policy": "fail",
                                },
                            }
                        ],
                    }
                ],
            }
            prepared = svc.prepare_work(str(src_dir), manifest)
            with database.transaction() as conn:
                saved = svc.submit_prepared(conn, prepared, Submission())
            return saved["tasks"][0]["task_id"]

        store = ExecutionStore(database, worker_id="w-subproc")
        store.register()
        supervisor = Supervisor(store)

        # 1. 400 片（200 hashing + 200 uploading_chunks，超过管道缓冲队列 256）完整受监督子进程执行成功
        ok_task_id = _submit_file("movie.bin")
        attempt_ok = store.claim()
        assert attempt_ok is not None and attempt_ok["task_id"] == ok_task_id
        supervisor.execute(attempt_ok)

        task_ok = svc.task(ok_task_id)
        assert task_ok["status"] == "SUCCEEDED"
        observed_ok = task_ok["attempt"]["execution"]["observed_events"]
        assert len(observed_ok) == 6, observed_ok.keys()
        with database.read() as conn:
            progress_rows = db.many(
                conn,
                select(db.events).where(
                    db.events.c.task_id == ok_task_id,
                    db.events.c.type == "engine.progress",
                ),
            )
        # 400 片分片 + 3 关键阶段收敛至 ~45 条以内
        assert 35 <= len(progress_rows) <= 60, len(progress_rows)

        # 2. 分片中段崩溃退出：observed_events 收敛后仍能准确确认已离开 precreate_intent，恢复为可重试而非 UNCERTAIN
        crash_task_id = _submit_file("crash_mid_chunks.bin")
        attempt_crash = store.claim()
        assert attempt_crash is not None and attempt_crash["task_id"] == crash_task_id
        supervisor.execute(attempt_crash)

        task_crash = svc.task(crash_task_id)
        assert task_crash["status"] == "RETRY_WAIT"
        crash_attempt = task_crash["attempt"]
        assert crash_attempt["exit_confirmed"] is True
        assert _has_uncleared_finalize_intent(crash_attempt) is False
        assert len(crash_attempt["execution"]["observed_events"]) == 3

        # 3. create_intent 后崩溃退出：关键阶段未被压缩覆盖，必须保守转 UNCERTAIN
        create_crash_id = _submit_file("crash_at_create.bin")
        attempt_create = store.claim()
        assert attempt_create is not None and attempt_create["task_id"] == create_crash_id
        supervisor.execute(attempt_create)

        task_create = svc.task(create_crash_id)
        assert task_create["status"] == "UNCERTAIN"
        assert _has_uncleared_finalize_intent(task_create["attempt"]) is True
        assert len(task_create["attempt"]["execution"]["observed_events"]) == 4
    finally:
        database.close()


def test_supervised_bilibili_subprocess_repetitive_uploading_and_601_preserved(tmp_path):
    """接缝 1（受监督真实子进程）：B 站子进程连续上报 120 条 uploading 与 submit_response(601)，端到端保持 UNCERTAIN 且 601 无损。"""
    import json
    from pathlib import Path
    import sys

    from sqlalchemy import select

    from upload_platform.adapters.bilibili.config import EngineConfig
    from upload_platform.application.contracts import Submission
    from upload_platform.application.service import Service
    from upload_platform.config import Config
    from upload_platform.execution.leases import ExecutionStore
    from upload_platform.execution.runtime import Supervisor
    from upload_platform.infrastructure.database import Database

    stub = tmp_path / "bili_601_stub.py"
    stub.write_text(
        """
import argparse, json, sys, time
from pathlib import Path

p = argparse.ArgumentParser()
p.add_argument("cmd")
p.add_argument("--identity-json")
args, _ = p.parse_known_args()
if args.cmd != "upload":
    sys.exit(1)
ident = json.loads(args.identity_json)
build_id = "bue-subproc-fixture"
mid = ident["expected_mid"]

def send(obj):
    print(json.dumps(obj, ensure_ascii=False), flush=True)

send({"identity": ident, "engine_build_id": build_id, "type": "hello", "sequence": 0})
req = json.loads(sys.stdin.readline())
res_path = Path(req["execution_directory"]) / "result.json"
history = []
seq = 0

def progress(phase, details, verified_mid=mid):
    global seq
    seq += 1
    msg = {
        "identity": ident,
        "engine_build_id": build_id,
        "type": "progress",
        "sequence": seq,
        "phase": phase,
        "at": time.time(),
        "verified_mid": verified_mid,
        "details": details,
    }
    history.append(msg)
    send(msg)

progress("request_accepted", {}, verified_mid=None)
for idx in range(1, 121):
    progress("uploading", {"parts": idx})
progress("waiting_submit", {})
progress(
    "submit_intent",
    {"submit_api": "web", "studio": {"videos": [{"filename": "k1"}]}, "video_keys": ["k1"]},
)
progress("submit_response", {"code": 601, "aid": None, "bvid": None, "video_keys": ["k1"]})
progress("finished", {"outcome": "uncertain", "submission_state": "unknown"}, verified_mid=mid)

res_path.write_text(
    json.dumps(
        {
            "identity": ident,
            "engine_build_id": build_id,
            "type": "result",
            "sequence": seq + 1,
            "verified_mid": mid,
            "outcome": "uncertain",
            "submission_state": "unknown",
            "error": {"code": "SUBMIT_UNCERTAIN"},
            "receipt": None,
            "history": history,
        },
        ensure_ascii=False,
    ),
    encoding="utf-8",
)
send(
    {
        "identity": ident,
        "engine_build_id": build_id,
        "type": "result",
        "sequence": seq + 1,
        "result_path": str(res_path),
    }
)
""".strip()
        + "\n",
        encoding="utf-8",
    )

    caps_file = tmp_path / "bili-caps.json"
    caps_file.write_text(
        json.dumps(
            {
                "protocol_version": 1,
                "engine_build_id": "bue-subproc-fixture",
                "submit_api": "web",
                "upload_ready": True,
                "verified_publish_modes": ["public"],
                "supports_self_only": False,
                "supports_hide_in_space": False,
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
    bili_cfg = EngineConfig(
        Path(sys.executable),
        "bue-subproc-fixture",
        tmp_path / "bili-state",
        caps_file,
        True,
        (str(stub),),
    )
    cfg = Config(
        tmp_path / "rt-bili-subproc",
        heartbeat_seconds=2,
        lease_seconds=10,
        handshake_timeout=10,
        cancel_timeout=5,
        execution_timeout=60,
        poll_seconds=0.05,
        bilibili=bili_cfg,
    )
    database = Database(cfg)
    database.initialize()
    try:
        svc = Service(database)
        acct_id = uid()
        cred_file = tmp_path / "bili-state" / "cred.json"
        cred_file.parent.mkdir(parents=True, exist_ok=True)
        cred_file.write_text('{"mid": "77777"}', encoding="utf-8")
        with database.transaction() as conn:
            conn.execute(
                insert(db.accounts).values(
                    id=acct_id,
                    platform="bilibili",
                    reference="bili-sub",
                    display_name="BiliSub",
                    concurrency_limit=1,
                    remote_user_id="77777",
                    credential_reference=str(cred_file),
                    enabled=True,
                    version=1,
                    preferences={},
                )
            )
        src_dir = tmp_path / "src-bili"
        src_dir.mkdir()
        (src_dir / "ep1.mp4").write_bytes(b"synthetic-mp4")
        wid = uid()
        manifest = {
            "version": 1,
            "work": {
                "id": wid,
                "ready": True,
                "title": "BiliSub601",
                "description": "受监督子进程验证",
                "tags": ["测试"],
            },
            "assets": {
                "videos": [{"id": "v1", "path": "ep1.mp4", "metadata": {"title": "第一段"}}]
            },
            "upload_units": [
                {
                    "id": "u1",
                    "mode": "independent",
                    "videos": ["v1"],
                    "targets": [
                        {
                            "platform": "bilibili",
                            "account": "bili-sub",
                            "options": {
                                "category_id": 171,
                                "copyright": 1,
                                "publish_mode": "public",
                            },
                        }
                    ],
                }
            ],
        }
        prepared = svc.prepare_work(str(src_dir), manifest)
        with database.transaction() as conn:
            saved = svc.submit_prepared(conn, prepared, Submission())
        task_id = saved["tasks"][0]["task_id"]

        store = ExecutionStore(database, worker_id="w-bili-sub")
        store.register()
        attempt = store.claim()
        assert attempt is not None and attempt["task_id"] == task_id
        Supervisor(store).execute(attempt)

        task = svc.task(task_id)
        assert task["status"] == "UNCERTAIN"
        observed = task["attempt"]["execution"]["observed_events"]
        assert len(observed) == 6, observed.keys()
        assert any(
            item["phase"] == "submit_response" and item["details"]["code"] == 601
            for item in observed.values()
        )
        with database.read() as conn:
            progress_rows = db.many(
                conn,
                select(db.events).where(
                    db.events.c.task_id == task_id,
                    db.events.c.type == "engine.progress",
                ),
            )
        # 120 条 uploading 被源头节流，仅保留少量里程碑 + 5 条关键阶段
        assert 6 <= len(progress_rows) <= 10, len(progress_rows)
    finally:
        database.close()


def test_task_and_directory_events_default_latest_and_before_sequence_paging(database, service):
    """MEM-PROGRESS-EVENT-BOUND（事件翻页契约）：默认拉最新一页、before_sequence 往前翻、索引命中无临时排序。"""
    import sqlite3

    at = now()
    acct_id = uid()
    wid = uid()
    rid = uid()
    unit_id = uid()
    target_id = uid()
    lid = uid()
    tid = uid()
    dlid = uid()
    did = uid()
    with database.transaction() as conn:
        conn.execute(
            insert(db.accounts).values(
                id=acct_id,
                platform="baidu",
                reference="bdu-ev",
                display_name="BaiduEv",
                concurrency_limit=1,
                remote_user_id="10002",
                credential_reference="cred-ev",
                enabled=True,
                version=1,
                preferences={},
            )
        )
        conn.execute(insert(db.roots).values(id=rid, directory=r"D:\mem\ev"))
        conn.execute(
            insert(db.works).values(
                id=wid,
                root_id=rid,
                manifest={"version": 2, "work": {"id": wid, "title": "Events"}},
                created_at=at,
                updated_at=at,
            )
        )
        conn.execute(
            insert(db.units).values(
                id=unit_id, work_id=wid, logical_id="u1", mode="file_set", snapshot={}
            )
        )
        conn.execute(
            insert(db.targets).values(
                id=target_id,
                unit_id=unit_id,
                platform="baidu",
                account_id=acct_id,
                enabled=True,
                options={},
            )
        )
        conn.execute(
            insert(db.ledgers).values(
                id=lid,
                work_id=wid,
                unit_logical_id="u1",
                mode="file_set",
                item_key="f1",
                platform="baidu",
                account_id=acct_id,
                current_task_id=None,
                round=0,
            )
        )
        conn.execute(
            insert(db.tasks).values(
                id=tid,
                work_id=wid,
                unit_id=unit_id,
                target_id=target_id,
                ledger_id=lid,
                account_id=acct_id,
                submission_round=1,
                status="RUNNING",
                version=1,
                snapshot={"mode": "file_set", "target": {"platform": "baidu"}},
                execution_type="immediate",
                scheduled_at=at,
                max_lateness_seconds=3600,
                retry_policy={"max_attempts": 1, "retry_delays_seconds": []},
                attempt_count=0,
                next_attempt_at=at,
                fence=0,
                created_at=at,
                updated_at=at,
            )
        )
        conn.execute(
            update(db.ledgers).where(db.ledgers.c.id == lid).values(current_task_id=tid, round=1)
        )
        conn.execute(
            insert(db.directory_ledgers).values(
                id=dlid,
                work_id=wid,
                unit_logical_id="u1",
                directory_logical_id="d1",
                platform="baidu",
                account_id=acct_id,
                current_operation_id=None,
                round=0,
            )
        )
        conn.execute(
            insert(db.directory_operations).values(
                id=did,
                work_id=wid,
                unit_id=unit_id,
                target_id=target_id,
                ledger_id=dlid,
                account_id=acct_id,
                submission_round=1,
                logical_id="d1",
                remote_path="/backup/d1",
                status="RUNNING",
                version=1,
                snapshot={"mode": "file_set", "target": {"platform": "baidu"}},
                execution_type="immediate",
                scheduled_at=at,
                max_lateness_seconds=3600,
                retry_policy={"max_attempts": 1, "retry_delays_seconds": []},
                attempt_count=0,
                next_attempt_at=at,
                fence=0,
                created_at=at,
                updated_at=at,
            )
        )
        conn.execute(
            update(db.directory_ledgers)
            .where(db.directory_ledgers.c.id == dlid)
            .values(current_operation_id=did, round=1)
        )
        for seq in range(1, 261):
            db.add_event(
                conn, tid, "engine.progress", {"seq": seq}, task_id=tid, at=at + seq, sequence=seq
            )
        for seq in range(1, 66):
            db.add_event(
                conn,
                did,
                "directory_engine.progress",
                {"seq": seq},
                directory_operation_id=did,
                at=at + seq,
                sequence=seq,
            )

    def _explain(sql, params):
        raw = sqlite3.connect(str(database.config.database))
        try:
            return [row[3] for row in raw.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()]
        finally:
            raw.close()

    # 检查默认最新一页与 before_sequence 均命中 events 唯一索引、无临时 B-Tree
    captured_params = []

    def capture_with_params(conn, cursor, statement, params, context, executemany):
        if "FROM events" in statement:
            captured_params.append((statement, params))

    event.listen(database.engine, "before_cursor_execute", capture_with_params)
    try:
        with TestClient(
            create_app(database.config, database, service), base_url=database.config.api_url
        ) as client:
            # 1. 默认拉最新一页（limit=100 -> 161..260 升序返回）
            p1 = client.get(f"/api/v1/tasks/{tid}/events?limit=100")
            assert p1.status_code == 200
            d1 = p1.json()
            assert [e["sequence"] for e in d1["items"]] == list(range(161, 261))
            assert d1["earliest_sequence"] == 161
            assert d1["next_sequence"] == 260
            assert d1["has_more"] is True

            # 2. before_sequence 往前翻页
            p2 = client.get(f"/api/v1/tasks/{tid}/events?before_sequence=161&limit=100")
            assert p2.status_code == 200
            d2 = p2.json()
            assert [e["sequence"] for e in d2["items"]] == list(range(61, 161))
            assert d2["earliest_sequence"] == 61
            assert d2["next_sequence"] == 160
            assert d2["has_more"] is True

            p3 = client.get(f"/api/v1/tasks/{tid}/events?before_sequence=61&limit=100")
            assert p3.status_code == 200
            d3 = p3.json()
            assert [e["sequence"] for e in d3["items"]] == list(range(1, 61))
            assert d3["earliest_sequence"] == 1
            assert d3["next_sequence"] == 60
            assert d3["has_more"] is False

            # 3. after_sequence 正向增量拉取
            p_after = client.get(f"/api/v1/tasks/{tid}/events?after_sequence=255&limit=100")
            assert p_after.status_code == 200
            d_after = p_after.json()
            assert [e["sequence"] for e in d_after["items"]] == [256, 257, 258, 259, 260]
            assert d_after["earliest_sequence"] == 256
            assert d_after["next_sequence"] == 260
            assert d_after["has_more"] is False

            # 4. 非法游标组合拦截
            both = client.get(f"/api/v1/tasks/{tid}/events?after_sequence=1&before_sequence=10")
            assert both.status_code == 422
            zero_before = client.get(f"/api/v1/tasks/{tid}/events?before_sequence=0")
            assert zero_before.status_code == 422

            # 5. 目录操作事件接口保持完全一致契约
            dp1 = client.get(f"/api/v1/directory-operations/{did}/events?limit=50")
            assert dp1.status_code == 200
            dd1 = dp1.json()
            assert [e["sequence"] for e in dd1["items"]] == list(range(16, 66))
            assert dd1["earliest_sequence"] == 16
            assert dd1["next_sequence"] == 65
            assert dd1["has_more"] is True

            dp2 = client.get(
                f"/api/v1/directory-operations/{did}/events?before_sequence=16&limit=50"
            )
            assert dp2.status_code == 200
            dd2 = dp2.json()
            assert [e["sequence"] for e in dd2["items"]] == list(range(1, 16))
            assert dd2["has_more"] is False

            # 6. CLI dispatch 同步适配：默认拉最新、--before-sequence 往前翻、--follow 禁止混用 --before-sequence
            from upload_platform.cli.main import dispatch, parser

            class _LocalClient:
                def read(self, route):
                    resp = client.get("/api/v1" + route)
                    assert resp.status_code == 200, resp.text
                    return resp.json()

            cli_parser = parser()
            cli_latest = dispatch(
                cli_parser.parse_args(["task", "events", tid, "--limit", "50"]), _LocalClient()
            )
            assert [e["sequence"] for e in cli_latest["items"]] == list(range(211, 261))
            assert cli_latest["has_more"] is True
            cli_earlier = dispatch(
                cli_parser.parse_args(
                    ["task", "events", tid, "--before-sequence", "211", "--limit", "50"]
                ),
                _LocalClient(),
            )
            assert [e["sequence"] for e in cli_earlier["items"]] == list(range(161, 211))

            import pytest
            from upload_platform.domain.core import Problem

            with pytest.raises(Problem) as follow_err:
                dispatch(
                    cli_parser.parse_args(
                        ["task", "events", tid, "--follow", "--before-sequence", "10"]
                    ),
                    _LocalClient(),
                )
            assert follow_err.value.code == "invalid_cursor"
    finally:
        event.remove(database.engine, "before_cursor_execute", capture_with_params)

    assert captured_params
    for sql, params in captured_params:
        plan = _explain(sql, params)
        assert any("USING INDEX" in line and "events" in line for line in plan), plan
        assert not any("SCAN events" in line or "TEMP B-TREE" in line for line in plan), plan
