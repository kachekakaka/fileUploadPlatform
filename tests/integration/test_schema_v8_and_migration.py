"""Schema v8 平台约束、v7/v6/v5 一步原子升级、中断恢复与安全回退集成测试。"""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

import pytest
from sqlalchemy import insert, select
from sqlalchemy.exc import IntegrityError

from upload_platform.config import Config
from upload_platform.domain.core import Problem, now, uid
from upload_platform.infrastructure import database as db
from upload_platform.infrastructure.migration import (
    inspect_database,
    rollback_upgrade,
    upgrade_database,
)


SCHEMA_V5_SQL = Path(__file__).parents[1] / "fixtures" / "schema-v5.sql"
SCHEMA_V6_SQL = Path(__file__).parents[1] / "fixtures" / "schema-v6.sql"
SCHEMA_V7_SQL = Path(__file__).parents[1] / "fixtures" / "schema-v7.sql"


def test_schema_v8_constraints_accept_20_digit_and_token_gdrive_uids(config):
    database = db.Database(config)
    database.initialize()
    try:
        assert db.SCHEMA_VERSION == 8
        assert inspect_database(config.database)["status"] == "v8_current"

        gdrive_acc_id = uid()
        live_20_digit_uid = "16789980335158611646"
        with database.transaction() as conn:
            conn.execute(
                insert(db.accounts).values(
                    id=gdrive_acc_id,
                    platform="gdrive",
                    reference=f"gdrive:{live_20_digit_uid}",
                    display_name="Google Drive 主账号",
                    concurrency_limit=1,
                    remote_user_id=live_20_digit_uid,
                    credential_reference=f"{live_20_digit_uid}-{uid()}.json",
                    enabled=True,
                )
            )
            # 也允许带前导零或字母下划线的稳定 permissionId（最多 128 字符）
            token_uid = "00_perm-Token_Abc123"
            conn.execute(
                insert(db.accounts).values(
                    id=uid(),
                    platform="gdrive",
                    reference=f"gdrive:{token_uid}",
                    display_name="Google Drive 令牌格式账号",
                    concurrency_limit=1,
                    remote_user_id=token_uid,
                    credential_reference=f"{token_uid}-{uid()}.json",
                    enabled=True,
                )
            )
            # account_maintenance 支持 gdrive
            conn.execute(
                insert(db.account_maintenance).values(
                    id=uid(),
                    account_id=gdrive_acc_id,
                    platform="gdrive",
                    kind="validate",
                    status="SUCCEEDED",
                    generation=1,
                    expected_mid=live_20_digit_uid,
                    old_credential_reference="old.json",
                    credential_reference="new.json",
                    execution={},
                    created_at=now(),
                    updated_at=now(),
                )
            )

        # gdrive 并发上限 != 1 或超长/空 remote_user_id 必须由 SQLite CHECK 约束拦截
        with pytest.raises(IntegrityError):
            with database.transaction() as conn:
                conn.execute(
                    insert(db.accounts).values(
                        id=uid(),
                        platform="gdrive",
                        reference="gdrive:bad-concurrency",
                        display_name="Bad",
                        concurrency_limit=2,
                        remote_user_id="12345",
                        credential_reference="cred.json",
                    )
                )
        with pytest.raises(IntegrityError):
            with database.transaction() as conn:
                conn.execute(
                    insert(db.accounts).values(
                        id=uid(),
                        platform="gdrive",
                        reference="gdrive:too-long",
                        display_name="BadLong",
                        concurrency_limit=1,
                        remote_user_id="a" * 129,
                        credential_reference="cred.json",
                    )
                )
    finally:
        database.close()


def _seed_v7_database(db_path: Path, bili_cred_dir: Path, baidu_cred_dir: Path) -> dict:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    bili_cred_dir.mkdir(parents=True, exist_ok=True)
    baidu_cred_dir.mkdir(parents=True, exist_ok=True)

    dep_id = uid()
    bili_acc = uid()
    baidu_acc = uid()
    bili_cred = f"88001-{uid()}.json"
    baidu_cred = f"99002-{uid()}.json"
    (bili_cred_dir / bili_cred).write_text("{}", encoding="utf-8")
    (baidu_cred_dir / baidu_cred).write_text("{}", encoding="utf-8")

    root_id = uid()
    work_id = uid()
    unit_id = uid()
    target_id = uid()
    dir_ledger_id = uid()
    dir_op_id = uid()
    task_ledger_id = uid()
    task_id = uid()
    batch_id = uid()
    engine_op_dir_id = uid()
    engine_op_task_id = uid()
    idem_id = uid()
    ts = 1767000000.0

    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(SCHEMA_V7_SQL.read_text(encoding="utf-8"))
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(
            "INSERT INTO schema_version(id, version, deployment_id) VALUES ('core', 7, ?)",
            (dep_id,),
        )
        conn.execute(
            "INSERT INTO accounts(id, platform, reference, display_name, concurrency_limit, remote_user_id, credential_reference, enabled, version, preferences) "
            "VALUES (?, 'fake', 'fake-default', 'Fake', 10, NULL, NULL, 1, 1, '{}')",
            (uid(),),
        )
        conn.execute(
            "INSERT INTO accounts(id, platform, reference, display_name, concurrency_limit, remote_user_id, credential_reference, enabled, version, preferences) "
            "VALUES (?, 'bilibili', 'bilibili:88001', 'B站账号', 2, '88001', ?, 1, 1, '{}')",
            (bili_acc, bili_cred),
        )
        conn.execute(
            "INSERT INTO accounts(id, platform, reference, display_name, concurrency_limit, remote_user_id, credential_reference, enabled, version, preferences) "
            "VALUES (?, 'baidu', 'baidu:99002', '百度账号', 1, '99002', ?, 1, 1, '{\"default_remote_directory\":\"/备份\"}')",
            (baidu_acc, baidu_cred),
        )
        conn.execute(
            "INSERT INTO account_maintenance(id, account_id, platform, kind, status, generation, expected_mid, old_credential_reference, credential_reference, execution, result, error, created_at, updated_at) "
            "VALUES (?, ?, 'baidu', 'login', 'SUCCEEDED', 1, '99002', NULL, ?, '{}', '{\"outcome\":\"succeeded\"}', NULL, ?, ?)",
            (uid(), baidu_acc, baidu_cred, ts, ts),
        )
        conn.execute(
            "INSERT INTO source_roots(id, directory) VALUES (?, 'D:\\media\\sample')",
            (root_id,),
        )
        conn.execute(
            "INSERT INTO upload_works(id, root_id, manifest, manifest_path, config_version, source, created_at, updated_at) "
            "VALUES (?, ?, '{\"version\":2}', NULL, NULL, NULL, ?, ?)",
            (work_id, root_id, ts, ts),
        )
        conn.execute(
            "INSERT INTO upload_units(id, work_id, logical_id, mode, snapshot) "
            "VALUES (?, ?, 'u1', 'file_set', '{}')",
            (unit_id, work_id),
        )
        conn.execute(
            "INSERT INTO upload_targets(id, unit_id, account_id, platform, enabled, options) "
            "VALUES (?, ?, ?, 'baidu', 1, '{\"remote_directory\":\"/备份\"}')",
            (target_id, unit_id, baidu_acc),
        )
        conn.execute(
            "INSERT INTO directory_ledgers(id, work_id, unit_logical_id, directory_logical_id, platform, account_id, current_operation_id, round) "
            "VALUES (?, ?, 'u1', '__target_root__', 'baidu', ?, NULL, 1)",
            (dir_ledger_id, work_id, baidu_acc),
        )
        conn.execute(
            "INSERT INTO directory_operations(id, work_id, unit_id, target_id, ledger_id, account_id, parent_operation_id, previous_operation_id, submission_round, logical_id, remote_path, status, result_source, remote_fs_id, blocked_reason, version, snapshot, execution_type, scheduled_at, max_lateness_seconds, retry_policy, attempt_count, next_attempt_at, current_attempt_id, fence, cancel_requested_at, evidence, last_observation, created_at, updated_at, completed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, 1, '__target_root__', '/备份', 'SUCCEEDED', 'created', '556677', NULL, 1, '{}', 'immediate', ?, 0, '{}', 1, ?, NULL, 1, NULL, '{}', NULL, ?, ?, ?)",
            (
                dir_op_id,
                work_id,
                unit_id,
                target_id,
                dir_ledger_id,
                baidu_acc,
                ts,
                ts,
                ts,
                ts,
                ts,
            ),
        )
        conn.execute(
            "UPDATE directory_ledgers SET current_operation_id = ? WHERE id = ?",
            (dir_op_id, dir_ledger_id),
        )
        conn.execute(
            "INSERT INTO submission_ledger(id, work_id, unit_logical_id, mode, item_key, platform, account_id, current_task_id, round) "
            "VALUES (?, ?, 'u1', 'file_set', 'f1', 'baidu', ?, NULL, 1)",
            (task_ledger_id, work_id, baidu_acc),
        )
        conn.execute(
            "INSERT INTO tasks(id, work_id, unit_id, target_id, ledger_id, account_id, previous_task_id, parent_directory_operation_id, submission_round, status, version, snapshot, execution_type, scheduled_at, max_lateness_seconds, retry_policy, attempt_count, next_attempt_at, current_attempt_id, fence, cancel_requested_at, created_at, updated_at, completed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, NULL, ?, 1, 'SUCCEEDED', 1, '{}', 'immediate', ?, 0, '{}', 1, ?, NULL, 1, NULL, ?, ?, ?)",
            (
                task_id,
                work_id,
                unit_id,
                target_id,
                task_ledger_id,
                baidu_acc,
                dir_op_id,
                ts,
                ts,
                ts,
                ts,
                ts,
            ),
        )
        conn.execute(
            "UPDATE submission_ledger SET current_task_id = ? WHERE id = ?",
            (task_id, task_ledger_id),
        )
        conn.execute(
            "INSERT INTO engine_operations(id, platform, owner_kind, task_id, directory_operation_id, submission_round, account_id, remote_user_id, input_digest, frozen_input, engine_build_id, checkpoint_ref, accepted_at, finalize_intent, created_at, updated_at) "
            "VALUES (?, 'baidu', 'directory_operation', NULL, ?, 1, ?, '99002', 'd1', '{}', 'bdu-0.1.0', NULL, ?, NULL, ?, ?)",
            (engine_op_dir_id, dir_op_id, baidu_acc, ts, ts, ts),
        )
        conn.execute(
            "INSERT INTO engine_operations(id, platform, owner_kind, task_id, directory_operation_id, submission_round, account_id, remote_user_id, input_digest, frozen_input, engine_build_id, checkpoint_ref, accepted_at, finalize_intent, created_at, updated_at) "
            "VALUES (?, 'baidu', 'task', ?, NULL, 1, ?, '99002', 'd2', '{}', 'bdu-0.1.0', NULL, ?, NULL, ?, ?)",
            (engine_op_task_id, task_id, baidu_acc, ts, ts, ts),
        )
        conn.execute(
            "INSERT INTO submission_batches(id, work_id, root_id, config_version, manifest_snapshot, source, kind, execution_type, created_at) "
            "VALUES (?, ?, ?, NULL, '{}', NULL, 'file_set', 'immediate', ?)",
            (batch_id, work_id, root_id, ts),
        )
        conn.execute(
            "INSERT INTO batch_members(id, batch_id, member_kind, task_id, directory_operation_id, ownership, position) "
            "VALUES (?, ?, 'directory_operation', NULL, ?, 'owned', 0)",
            (uid(), batch_id, dir_op_id),
        )
        conn.execute(
            "INSERT INTO batch_members(id, batch_id, member_kind, task_id, directory_operation_id, ownership, position) "
            "VALUES (?, ?, 'task', ?, NULL, 'owned', 1)",
            (uid(), batch_id, task_id),
        )
        conn.execute(
            "INSERT INTO idempotency_keys(id, scope, key, request, http_status, response) "
            "VALUES (?, 'POST:/submissions', ?, '{}', 201, '{\"status\":\"accepted\"}')",
            (idem_id, uid()),
        )
        conn.commit()
    return {
        "deployment_id": dep_id,
        "task_id": task_id,
        "dir_op_id": dir_op_id,
        "batch_id": batch_id,
        "idem_id": idem_id,
    }


def test_v7_to_v8_upgrade_crash_recovery_rollback_and_post_write_rollback_block(tmp_path: Path):
    workspace = tmp_path / "portable_data"
    core_dir = workspace / "core"
    bili_priv = workspace / "bilibili-private" / "credentials"
    baidu_priv = workspace / "baidu-private" / "credentials"
    seeded = _seed_v7_database(core_dir / "core.sqlite3", bili_priv, baidu_priv)

    assert inspect_database(core_dir / "core.sqlite3") == {
        "status": "v7_upgradeable",
        "version": 7,
        "deployment_id": seeded["deployment_id"],
    }

    cfg = Config(core_dir)

    # 模拟 SQL 提交后崩溃，再重跑 upgrade_database 自动收尾为 finalized
    def crash_after_commit(stage: str):
        if stage == "after_sql_commit":
            raise RuntimeError("simulated power loss after v7->v8 commit")

    with pytest.raises(RuntimeError, match="simulated power loss"):
        upgrade_database(cfg, fault=crash_after_commit)

    resumed = upgrade_database(cfg)
    assert resumed["status"] == "finalized"
    assert resumed["deployment_id"] == seeded["deployment_id"]
    assert inspect_database(core_dir / "core.sqlite3") == {
        "status": "v8_current",
        "version": 8,
        "deployment_id": seeded["deployment_id"],
    }

    # 无新增写入时可安全回退回 v7_upgradeable，且历史数据毫发无损
    rolled = rollback_upgrade(cfg, expected_deployment=seeded["deployment_id"])
    assert rolled == {"status": "rolled_back", "deployment_id": seeded["deployment_id"]}
    assert inspect_database(core_dir / "core.sqlite3")["status"] == "v7_upgradeable"

    # 再次一步正常升级至 v8，写入一条新 Google Drive 账号与 engine_operations 记录，随后验证回退被保护拦截
    upgraded = upgrade_database(cfg)
    assert upgraded["status"] == "upgraded"
    database = db.Database(cfg)
    assert database.initialize() == seeded["deployment_id"]
    try:
        with database.transaction() as conn:
            assert db.get(conn, db.tasks, seeded["task_id"])["status"] == "SUCCEEDED"
            assert (
                db.get(conn, db.directory_operations, seeded["dir_op_id"])["remote_fs_id"]
                == "556677"
            )
            assert db.get(conn, db.idempotency, seeded["idem_id"])["http_status"] == 201
            gd_acc = uid()
            conn.execute(
                insert(db.accounts).values(
                    id=gd_acc,
                    platform="gdrive",
                    reference="gdrive:16789980335158611646",
                    display_name="GDrive Live",
                    concurrency_limit=1,
                    remote_user_id="16789980335158611646",
                    credential_reference=f"16789980335158611646-{uid()}.json",
                    enabled=True,
                )
            )
            conn.execute(
                insert(db.engine_operations).values(
                    id=uid(),
                    platform="gdrive",
                    owner_kind="task",
                    task_id=seeded["task_id"],
                    directory_operation_id=None,
                    submission_round=2,
                    account_id=gd_acc,
                    remote_user_id="16789980335158611646",
                    input_digest="digest-gd",
                    frozen_input={},
                    engine_build_id="gdu-0.1.0",
                    created_at=now(),
                    updated_at=now(),
                )
            )
            assert len(db.many(conn, select(db.accounts))) == 4
    finally:
        database.close()

    with pytest.raises(Problem) as blocked_exc:
        rollback_upgrade(cfg, expected_deployment=seeded["deployment_id"])
    assert blocked_exc.value.code == "rollback_blocked"


@pytest.mark.parametrize(
    ("fixture_sql", "source_ver", "expected_status"),
    [
        (SCHEMA_V6_SQL, 6, "v6_upgradeable"),
        (SCHEMA_V5_SQL, 5, "v5_upgradeable"),
    ],
)
def test_v6_and_v5_still_upgrade_in_one_step_to_v8_and_rollback(
    tmp_path: Path, fixture_sql: Path, source_ver: int, expected_status: str
):
    core_dir = tmp_path / f"from_v{source_ver}" / "core"
    core_dir.mkdir(parents=True)
    db_file = core_dir / "core.sqlite3"
    dep_id = uid()
    with closing(sqlite3.connect(db_file)) as conn:
        conn.executescript(fixture_sql.read_text(encoding="utf-8"))
        conn.execute(
            "INSERT INTO schema_version(id, version, deployment_id) VALUES ('core', ?, ?)",
            (source_ver, dep_id),
        )
        if source_ver == 5:
            conn.execute(
                "INSERT INTO accounts(id, platform, reference, display_name, status, concurrency_limit, remote_user_id, credential_reference, enabled, version) "
                "VALUES (?, 'fake', 'fake-default', 'Fake', 'ACTIVE', 10, NULL, NULL, 1, 1)",
                (uid(),),
            )
        else:
            conn.execute(
                "INSERT INTO accounts(id, platform, reference, display_name, concurrency_limit, remote_user_id, credential_reference, enabled, version, preferences) "
                "VALUES (?, 'fake', 'fake-default', 'Fake', 10, NULL, NULL, 1, 1, '{}')",
                (uid(),),
            )
        conn.commit()

    assert inspect_database(db_file)["status"] == expected_status
    cfg = Config(core_dir)
    res = upgrade_database(cfg)
    assert res["status"] == "upgraded"
    assert inspect_database(db_file) == {
        "status": "v8_current",
        "version": 8,
        "deployment_id": dep_id,
    }
    rolled = rollback_upgrade(cfg, expected_deployment=dep_id)
    assert rolled["status"] == "rolled_back"
    assert inspect_database(db_file)["status"] == expected_status


def _make_pe_stub_engine(dest_dir: Path, exe_name: str, caps_payload: dict) -> Path:
    from pip._vendor.distlib.scripts import ScriptMaker

    dest_dir.mkdir(parents=True, exist_ok=True)
    caps_json = json.dumps(caps_payload, ensure_ascii=False)
    (dest_dir / "capabilities.json").write_text(caps_json, encoding="utf-8")
    src_dir = dest_dir / "_stub_src"
    src_dir.mkdir(parents=True, exist_ok=True)
    src_script = src_dir / exe_name.removesuffix(".exe")
    src_script.write_text(
        "#!python\n"
        "import sys\n"
        "if len(sys.argv) >= 2 and sys.argv[1] == 'capabilities':\n"
        f"    sys.stdout.write({caps_json!r})\n"
        "    sys.exit(0)\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    maker = ScriptMaker(str(src_dir), str(dest_dir))
    maker.executable = sys.executable
    maker.make(src_script.name)
    src_script.unlink(missing_ok=True)
    src_dir.rmdir()
    exe_path = dest_dir / exe_name
    assert exe_path.is_file()
    return exe_path


def _stage_three_engine_portable_bundle(bundle_dir: Path) -> dict[str, Path]:
    import shutil

    repo_root = Path(__file__).resolve().parents[2]
    runtime = bundle_dir / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    base = Path(sys.base_prefix)
    ver = f"{sys.version_info.major}{sys.version_info.minor}"
    for filename in (
        "python.exe",
        "pythonw.exe",
        f"python{ver}.dll",
        "python3.dll",
        "vcruntime140.dll",
        "vcruntime140_1.dll",
    ):
        src = base / filename
        if src.is_file():
            shutil.copy2(src, runtime / filename)

    pth_lines: list[str] = []
    seen: set[str] = set()
    for entry in [str(repo_root / "src"), str(base / "Lib"), str(base / "DLLs"), *sys.path]:
        if entry and Path(entry).exists():
            resolved = str(Path(entry).resolve())
            if resolved not in seen:
                seen.add(resolved)
                pth_lines.append(resolved)
    for sp in (Path(sys.prefix) / "Lib" / "site-packages", base / "Lib" / "site-packages"):
        for sub in ("win32", "win32/lib", "Pythonwin", "pywin32_system32"):
            cand = sp / sub
            if cand.is_dir():
                resolved = str(cand.resolve())
                if resolved not in seen:
                    seen.add(resolved)
                    pth_lines.append(resolved)
        sys32 = sp / "pywin32_system32"
        if sys32.is_dir():
            for dll in sys32.glob("*.dll"):
                shutil.copy2(dll, runtime / dll.name)
    pth_lines.append("import site")
    (runtime / f"python{ver}._pth").write_text("\n".join(pth_lines) + "\n", encoding="utf-8")

    dash = repo_root / "web" / "dist"
    if (dash / "index.html").is_file():
        shutil.copytree(dash, bundle_dir / "dashboard")
    else:
        (bundle_dir / "dashboard" / "assets").mkdir(parents=True, exist_ok=True)
        (bundle_dir / "dashboard" / "index.html").write_text(
            "<!doctype html><title>UP</title>", encoding="utf-8"
        )

    bili_exe = _make_pe_stub_engine(
        bundle_dir / "engines" / "bue-0.2.0",
        "bilibili-upload-engine.exe",
        {
            "protocol_version": 1,
            "engine_build_id": "bue-0.2.0",
            "platform_verification": "verified",
            "submit_api": "web",
            "upload_ready": True,
            "supports_self_only": True,
            "supports_hide_in_space": True,
            "verified_publish_modes": ["public", "self_only"],
            "verified_hide_in_space": True,
            "commands": ["capabilities", "login", "validate", "renew", "upload", "query"],
            "login_interaction": {
                "version": 1,
                "modes": ["terminal", "machine"],
                "image_type": "image/png",
            },
            "metadata_limits": {"part_count": 200},
        },
    )
    baidu_exe = _make_pe_stub_engine(
        bundle_dir / "engines" / "bdu-0.2.0",
        "baidu-upload-engine.exe",
        {
            "protocol_version": 1,
            "engine_build_id": "bdu-0.2.0",
            "fixture_mode": False,
            "auth_routes": ["qr"],
            "login_interaction": {
                "version": 1,
                "modes": ["machine"],
                "image_type": "image/png",
            },
            "supervised_exec": True,
            "chunk_concurrency": 1,
            "implemented_conflict_fail": True,
            "implemented_zero_byte": True,
            "implemented_empty_dir": True,
            "verified_supervised_exec": True,
        },
    )
    gdrive_exe = _make_pe_stub_engine(
        bundle_dir / "engines" / "gdu-0.1.0",
        "gdrive-upload-engine.exe",
        {
            "protocol_version": 1,
            "engine_build_id": "gdu-0.1.0",
            "fixture_mode": False,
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
            "verified_supervised_exec": False,
        },
    )

    (bundle_dir / "release.json").write_text(
        json.dumps(
            {
                "release": "0.3.0-triple",
                "platform_version": "0.2.0",
                "engine_build_id": "bue-0.2.0",
                "baidu_engine_build_id": "bdu-0.2.0",
                "gdrive_engine_build_id": "gdu-0.1.0",
                "python_version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
                "architecture": "windows-x64",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return {"bilibili": bili_exe, "baidu": baidu_exe, "gdrive": gdrive_exe}


def test_portable_three_engine_gdrive_lock_oauth_invalid_isolation_and_v7_upgrade_rollback(
    tmp_path: Path,
):
    """G08 端到端：三引擎便携包对 v7 双引擎目录 upgrade -> start --no-worker -> stop -> rollback 零残留，
    以及 oauth_client_invalid 配置损坏与锁住 gdrive-upload-engine.exe 时的三引擎隔离与自动恢复。"""
    import socket
    import time

    from helpers.engine_isolation import lock_engine_image
    from upload_platform.portable import Portable

    bundle = tmp_path / "bundle3"
    exes = _stage_three_engine_portable_bundle(bundle)

    # 1. 构造含 B 站与百度历史数据的 v7 便携工作区（尚无 gdrive-engine.json / runtime-config.json）
    data_dir = tmp_path / "portable_v7_ws"
    core_dir = data_dir / "core"
    bili_priv = data_dir / "bilibili-private"
    baidu_priv = data_dir / "baidu-private"
    seeded = _seed_v7_database(
        core_dir / "core.sqlite3", bili_priv / "credentials", baidu_priv / "credentials"
    )
    (data_dir / "engine.json").write_text(
        json.dumps(
            {
                "executable": str(exes["bilibili"]),
                "build_id": "bue-0.2.0",
                "capabilities_file": str(exes["bilibili"].parent / "capabilities.json"),
                "state_root": str(bili_priv),
                "allow_self_only": True,
                "allow_hide_in_space": True,
            }
        ),
        encoding="utf-8",
    )
    (data_dir / "baidu-engine.json").write_text(
        json.dumps(
            {
                "executable": str(exes["baidu"]),
                "build_id": "bdu-0.2.0",
                "capabilities_file": str(exes["baidu"].parent / "capabilities.json"),
                "state_root": str(baidu_priv),
            }
        ),
        encoding="utf-8",
    )

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    manager = Portable(
        bundle,
        tmp_path / "localappdata" / "fileUploadPlatform" / "g08-triple",
        api_url=f"http://127.0.0.1:{port}",
    )
    dep = seeded["deployment_id"]

    try:
        # 2. Portable.upgrade -> start(worker=False) -> stop -> rollback（验证 runtime-config.json 与 gdrive-engine.json 完整清理）
        up1 = manager.upgrade(data_dir=data_dir, expected_deployment=dep)
        assert up1["status"] == "upgraded"
        assert inspect_database(core_dir / "core.sqlite3")["status"] == "v8_current"
        assert (data_dir / "gdrive-engine.json").is_file()

        drill_start = manager.start(data_dir=data_dir, expected_deployment=dep, worker=False)
        assert drill_start["status"] == "started"
        assert (data_dir / "runtime-config.json").is_file()
        plats_drill = {p["id"]: p for p in manager.diagnostics("platforms")["items"]}
        assert plats_drill["bilibili"]["enabled"] is True
        assert plats_drill["baidu"]["enabled"] is True
        assert plats_drill["gdrive"]["configured"] is True
        assert plats_drill["gdrive"]["enabled"] is False
        assert plats_drill["gdrive"]["reason"] == "oauth_client_not_configured"
        assert manager.stop(data_dir=data_dir, expected_deployment=dep)["status"] == "stopped"

        rb1 = manager.rollback(data_dir=data_dir, expected_deployment=dep)
        assert rb1["status"] == "rolled_back"
        assert inspect_database(core_dir / "core.sqlite3")["status"] == "v7_upgradeable"
        assert not (data_dir / "gdrive-engine.json").exists()
        assert not (data_dir / "gdrive-private").exists()
        assert not (data_dir / "runtime-config.json").exists()

        # 3. 正式升级至 v8，先放入损坏的 oauth_client.json，验证 oauth_client_invalid 仅隔离 Google Drive 绝不拖停 B 站与百度
        assert manager.upgrade(data_dir=data_dir, expected_deployment=dep)["status"] == "upgraded"
        gd_cfg_path = data_dir / "gdrive-engine.json"
        gd_cfg_obj = json.loads(gd_cfg_path.read_text(encoding="utf-8"))
        oauth_path = Path(gd_cfg_obj["oauth_client_file"])
        oauth_path.parent.mkdir(parents=True, exist_ok=True)
        oauth_path.write_text("{corrupted-json", encoding="utf-8")

        st_bad_oauth = manager.start(data_dir=data_dir, expected_deployment=dep)
        assert st_bad_oauth["status"] == "started"
        plats_bad_oauth = {p["id"]: p for p in manager.diagnostics("platforms")["items"]}
        assert plats_bad_oauth["bilibili"]["enabled"] is True
        assert plats_bad_oauth["baidu"]["enabled"] is True
        assert plats_bad_oauth["gdrive"]["enabled"] is False
        assert plats_bad_oauth["gdrive"]["reason"] == "oauth_client_invalid"
        assert manager.stop(data_dir=data_dir, expected_deployment=dep)["status"] == "stopped"

        # 4. 写入有效 oauth_client.json，锁住 gdrive-upload-engine.exe 启动便携包：B 站与百度正常，解锁后 Google Drive 自动恢复！
        oauth_path.write_text(
            json.dumps(
                {
                    "installed": {
                        "client_id": "123-portable.apps.googleusercontent.com",
                        "client_secret": "GOCSPX-portable-secret",
                    }
                }
            ),
            encoding="utf-8",
        )
        with lock_engine_image(exes["gdrive"]):
            st_locked = manager.start(data_dir=data_dir, expected_deployment=dep)
            assert st_locked["status"] == "started"
            assert "Google Drive" in st_locked["warning"] and "暂不可用" in st_locked["warning"]
            plats_locked = {p["id"]: p for p in manager.diagnostics("platforms")["items"]}
            assert plats_locked["bilibili"]["enabled"] is True
            assert plats_locked["baidu"]["enabled"] is True
            assert plats_locked["gdrive"]["configured"] is True
            assert plats_locked["gdrive"]["enabled"] is False
            assert plats_locked["gdrive"]["reason"] == "engine_unavailable"

        # 解锁后等待后台 EngineIsolation 自动复查恢复 Google Drive
        deadline = time.monotonic() + 20
        recovered = False
        while time.monotonic() < deadline:
            plats_now = {p["id"]: p for p in manager.diagnostics("platforms")["items"]}
            if plats_now["gdrive"]["enabled"] is True:
                recovered = True
                break
            time.sleep(0.5)
        assert recovered, f"解锁后 Google Drive 未在时限内自动恢复: {plats_now['gdrive']}"
    finally:
        try:
            manager.stop(data_dir=data_dir, expected_deployment=dep)
        except Exception:
            pass
