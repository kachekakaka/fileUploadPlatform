"""P5 Windows 便携版 A/B 隔离、真实生产百度引擎校验与 0.2.0(v5)→v6 副本升级/演练/回退端到端测试。"""

from contextlib import closing
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import time

import httpx
import pytest

from upload_platform.application.contracts import Manifest, Registration, Submission
from upload_platform.application.service import normalized_request
from upload_platform.config import Config
from upload_platform.domain.core import Problem, canonical, now, uid
from upload_platform.infrastructure.migration import (
    inspect_database,
    rollback_v5_upgrade,
    upgrade_v5_to_v6,
)
from upload_platform.portable import (
    Portable,
    baidu_engine_capabilities,
    existing_deployment,
    validate_profile,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_V5_SQL = Path(__file__).resolve().parents[1] / "fixtures" / "schema-v5.sql"
SCHEMA_V1_SQL = Path(__file__).resolve().parents[1] / "fixtures" / "schema-v1.sql"
BAIDU_RELEASE_DIR = os.getenv("BAIDU_RELEASE_ENGINE_DIR")
BUE_RELEASE_DIR = os.getenv("BUE_RELEASE_ENGINE_DIR")

pytestmark = pytest.mark.skipif(os.name != "nt", reason="requires Windows portable runtime")


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _stage_local_portable_bundle(
    destination: Path,
    *,
    release_name: str,
    baidu_engine_dir: Path,
    baidu_build_id: str = "bdu-0.2.0",
) -> Path:
    """在临时目录组装真实便携包布局（真实独立 python.exe + web/dist + 正式百度引擎）。"""
    destination.mkdir(parents=True, exist_ok=True)
    runtime = destination / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    base = Path(sys.base_prefix)
    ver = f"{sys.version_info.major}{sys.version_info.minor}"
    for filename in (
        "python.exe",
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
    for entry in [
        str(REPO_ROOT / "src"),
        str(base / "Lib"),
        str(base / "DLLs"),
        *sys.path,
    ]:
        if not entry:
            continue
        candidate = Path(entry)
        if candidate.exists():
            resolved = str(candidate.resolve())
            if resolved not in seen:
                seen.add(resolved)
                pth_lines.append(resolved)
    for sp in (Path(sys.prefix) / "Lib" / "site-packages", base / "Lib" / "site-packages"):
        for sub in ("win32", "win32/lib", "Pythonwin", "pywin32_system32"):
            candidate = sp / sub
            if candidate.is_dir():
                resolved = str(candidate.resolve())
                if resolved not in seen:
                    seen.add(resolved)
                    pth_lines.append(resolved)
        sys32 = sp / "pywin32_system32"
        if sys32.is_dir():
            for dll in sys32.glob("*.dll"):
                shutil.copy2(dll, runtime / dll.name)
    pth_lines.append("import site")
    (runtime / f"python{ver}._pth").write_text("\n".join(pth_lines) + "\n", encoding="utf-8")

    dashboard_dist = REPO_ROOT / "web" / "dist"
    if (dashboard_dist / "index.html").is_file():
        shutil.copytree(dashboard_dist, destination / "dashboard")
    else:
        (destination / "dashboard" / "assets").mkdir(parents=True, exist_ok=True)
        (destination / "dashboard" / "index.html").write_text(
            "<!doctype html><title>Upload Platform</title>", encoding="utf-8"
        )

    engine_target = destination / "engines" / baidu_build_id
    engine_target.mkdir(parents=True, exist_ok=True)
    for name in ("baidu-upload-engine.exe", "capabilities.json"):
        shutil.copy2(baidu_engine_dir / name, engine_target / name)

    (destination / "release.json").write_text(
        json.dumps(
            {
                "release": release_name,
                "platform_version": "0.2.0",
                "baidu_engine_build_id": baidu_build_id,
                "python_version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
                "architecture": "windows-x64",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return destination


def _run_control(
    bundle: Path,
    action: str,
    data_dir: Path,
    *,
    local_appdata: Path,
    profile: str | None = None,
    api_url: str | None = None,
    expected: str | None = None,
    no_worker: bool = False,
    expected_code: int = 0,
) -> dict:
    args = [
        str(bundle / "runtime" / "python.exe"),
        "-B",
        "-X",
        "utf8",
        "-m",
        "upload_platform.portable_control",
        action,
        "--bundle",
        str(bundle),
        "--data-dir",
        str(data_dir),
    ]
    if profile is not None:
        args += ["--profile", profile]
    if api_url is not None:
        args += ["--api-url", api_url]
    if expected is not None:
        args += ["--expected-deployment", expected]
    if no_worker:
        args += ["--no-worker"]
    env = dict(os.environ)
    env["LOCALAPPDATA"] = str(local_appdata)
    completed = subprocess.run(
        args,
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=90,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert not completed.stderr, completed.stderr
    assert len(completed.stdout.splitlines()) == 1
    payload = json.loads(completed.stdout)
    assert completed.returncode == expected_code, (completed.returncode, payload)
    assert payload["ok"] == (expected_code == 0) and payload["version"] == 1
    return payload


@pytest.mark.skipif(
    not (BAIDU_RELEASE_DIR and BUE_RELEASE_DIR), reason="requires both release engines"
)
@pytest.mark.parametrize("blocked", ["bilibili", "baidu"])
def test_dual_engine_isolation_and_repair(tmp_path, blocked):
    from helpers.engine_isolation import lock_engine_image

    bundle = _stage_local_portable_bundle(
        tmp_path / "bundle", release_name="dual-test", baidu_engine_dir=Path(BAIDU_RELEASE_DIR)
    )
    release = bundle / "release.json"
    manifest = json.loads(release.read_text(encoding="utf-8"))
    bili = Path(BUE_RELEASE_DIR)
    manifest["engine_build_id"] = json.loads(
        (bili / "capabilities.json").read_text(encoding="utf-8")
    )["engine_build_id"]
    release.write_text(json.dumps(manifest), encoding="utf-8")
    dest = bundle / "engines" / manifest["engine_build_id"]
    dest.mkdir()
    for name in ("capabilities.json", "bilibili-upload-engine.exe"):
        shutil.copy2(bili / name, dest / name)
    images = {
        "bilibili": dest / "bilibili-upload-engine.exe",
        "baidu": bundle / "engines" / manifest["baidu_engine_build_id"] / "baidu-upload-engine.exe",
    }
    healthy = next(key for key in images if key != blocked)
    local, data = tmp_path / "local", tmp_path / "data"
    url = f"http://127.0.0.1:{_free_port()}"
    manager = Portable(bundle, local / "fileUploadPlatform" / "isolated", api_url=url)
    deployment = None

    def control(action="start", code=0):
        return _run_control(
            bundle,
            action,
            data,
            local_appdata=local,
            profile="isolated",
            api_url=url,
            expected=deployment,
            expected_code=code,
        )

    def platforms():
        return {p["id"]: p for p in manager.diagnostics("platforms")["items"]}

    def wait_for(check, timeout=25):
        deadline = time.monotonic() + timeout
        while not check():
            assert time.monotonic() < deadline
            time.sleep(0.2)

    try:
        with lock_engine_image(images[blocked]):
            with lock_engine_image(images[healthy]):
                assert control(code=1)["code"] == "portable_engine"
                assert not (data / "core/core.sqlite3").exists()
            started = control()
            deployment = started["deployment_id"]
            assert started["status"] == "started"
            assert "暂" in started["message"]
            configs = [data / "engine.json", data / "baidu-engine.json"]
            before = [p.read_bytes() for p in configs]
            first = platforms()
            assert first[healthy]["enabled"] and first[healthy]["capabilities"]["login"]
            assert first[blocked]["configured"] and not first[blocked]["enabled"]
            assert first[blocked]["reason"] == "engine_unavailable"
            assert not first[blocked]["capabilities"]["login"]
            assert control()["status"] == "reused"
            for role, other in (("worker", "server"), ("server", "worker")):
                record = manager.record(role, deployment, data)
                survivor = manager.record(other, deployment, data)
                manager.marker(record["token"]).touch()
                wait_for(lambda: manager.record(role, deployment, data) is None)
                repaired = control()
                assert repaired["status"] == "repaired" and repaired["started_roles"] == [role]
                assert manager.record(other, deployment, data)["pid"] == survivor["pid"]
                assert repaired["deployment_id"] == deployment
                assert platforms()[blocked]["reason"] == "engine_unavailable"
            assert [p.read_bytes() for p in configs] == before
        # Repeated probes during both repairs may already have reached the 60 s backoff.
        wait_for(lambda: platforms()[blocked]["enabled"], timeout=75)
        assert platforms()[healthy]["enabled"]
        if blocked == "bilibili":
            # A live API must also learn of an image lock first encountered by a login.
            worker = manager.record("worker", deployment, data)
            manager.marker(worker["token"]).touch()
            wait_for(lambda: manager.record("worker", deployment, data) is None)
            with lock_engine_image(images[blocked]):
                response = httpx.post(
                    url + "/api/v1/account-login-sessions",
                    headers={
                        "X-Upload-Platform-Client": "cli-v1",
                        "Idempotency-Key": uid(),
                        "X-Upload-Platform-Deployment": deployment,
                    },
                    json={"platform": blocked},
                    trust_env=False,
                )
                assert response.status_code == 202, response.text
                sid = response.json()["session_id"]
                wait_for(
                    lambda: (
                        manager.diagnostics("account-login-sessions/" + sid)["outcome"] == "failed"
                    )
                )
                assert platforms()[blocked]["reason"] == "engine_unavailable"
            wait_for(lambda: platforms()[blocked]["enabled"])
            assert manager.record("worker", deployment, data) is None
        else:
            with lock_engine_image(images[blocked].with_name("capabilities.json")):
                assert control(code=1)["code"] == "portable_engine"
            assert manager.health(deployment)["api"] == "ready"
        assert control("stop")["status"] == "stopped"
    finally:
        _cleanup_isolated_profiles(local)


def _cleanup_isolated_profiles(local_appdata: Path) -> None:
    """在 finally 中扫描隔离 LOCALAPPDATA 下所有 profile 的角色记录，逐一停机并兜底落 .stop 标记。"""
    root = local_appdata / "fileUploadPlatform"
    if not root.is_dir():
        return
    for home in root.iterdir():
        if not home.is_dir():
            continue
        stopped_via_control = False
        for role in ("worker", "server"):
            rec_file = home / f"{role}.json"
            if not rec_file.is_file():
                continue
            try:
                rec = json.loads(rec_file.read_text(encoding="utf-8"))
                bundle = Path(rec["bundle"])
                data = Path(rec["data"])
                dep = rec["deployment_id"]
                api_url = rec.get("api_url", "http://127.0.0.1:8765")
            except (OSError, ValueError, KeyError):
                continue
            if not stopped_via_control:
                try:
                    subprocess.run(
                        [
                            str(bundle / "runtime" / "python.exe"),
                            "-B",
                            "-X",
                            "utf8",
                            "-m",
                            "upload_platform.portable_control",
                            "stop",
                            "--bundle",
                            str(bundle),
                            "--data-dir",
                            str(data),
                            "--profile",
                            home.name,
                            "--api-url",
                            api_url,
                            "--expected-deployment",
                            dep,
                        ],
                        env={**os.environ, "LOCALAPPDATA": str(local_appdata)},
                        capture_output=True,
                        timeout=30,
                        creationflags=subprocess.CREATE_NO_WINDOW,
                    )
                    stopped_via_control = True
                except Exception:
                    token = rec.get("token")
                    if isinstance(token, str) and token:
                        try:
                            (home / f"{token}.stop").touch()
                        except OSError:
                            pass


def _seed_v5_portable_copy(
    data_dir: Path,
    work_dir: Path,
    v1_manifest: dict,
    *,
    external_bili_root: Path | None = None,
    with_due_schedule_and_queued_task: bool = False,
    wal_mode: bool = True,
) -> dict:
    """按 0.2.0 便携布局构造完整 WAL 模式 v5 数据库副本与配套文件（含外部私有根、Core 证据子目录与 A33 幂等记录）。"""
    db_path = data_dir / "core" / "core.sqlite3"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    deployment_id = uid()
    at = now()
    fake_acct = uid()
    bili_acct = uid()
    inactive_acct = uid()
    root_id = uid()
    work_id = v1_manifest["work"]["id"]
    unit_id = uid()
    asset_v1 = uid()
    target_id = uid()
    ledger_id = uid()
    task_id = uid()
    queued_ledger_id = uid()
    queued_task_id = uid()
    worker_id = uid()
    attempt_id = uid()
    event_id = uid()
    schedule_id = uid()

    key_register = uid()
    key_submit = uid()
    key_resubmit = uid()
    key_unified = uid()
    reg_model = Registration(directory=str(work_dir), manifest=deepcopy(v1_manifest))
    sub_model = Submission(directory=str(work_dir), manifest=deepcopy(v1_manifest))
    resub_model = Submission(directory=str(work_dir), manifest=deepcopy(v1_manifest))
    reg_req = canonical(normalized_request(reg_model))
    sub_req = canonical(normalized_request(sub_model))
    resub_req = canonical(normalized_request(resub_model))
    legacy_cfg_version = "a" * 64
    unified_receipt = {
        "work_id": work_id,
        "task_ids": [task_id],
        "status": "accepted",
        "config_version": legacy_cfg_version,
    }

    with closing(sqlite3.connect(db_path)) as conn:
        if wal_mode:
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(SCHEMA_V5_SQL.read_text(encoding="utf-8"))
        conn.execute(
            "INSERT INTO schema_version(id, version, deployment_id) VALUES ('core', 5, ?)",
            (deployment_id,),
        )
        conn.execute(
            "INSERT INTO accounts(id, platform, reference, display_name, status, concurrency_limit, remote_user_id, credential_reference, enabled, version) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (fake_acct, "fake", "fake-default", "Fake Account", "ACTIVE", 1, None, None, 1, 1),
        )
        conn.execute(
            "INSERT INTO accounts(id, platform, reference, display_name, status, concurrency_limit, remote_user_id, credential_reference, enabled, version) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                bili_acct,
                "bilibili",
                "bilibili:4242",
                "B站日常号",
                "ACTIVE",
                3,
                "4242",
                "4242-v1.json",
                1,
                2,
            ),
        )
        conn.execute(
            "INSERT INTO accounts(id, platform, reference, display_name, status, concurrency_limit, remote_user_id, credential_reference, enabled, version) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (inactive_acct, "fake", "legacy-inactive", "旧停用号", "INACTIVE", 1, None, None, 1, 1),
        )
        conn.execute(
            "INSERT INTO source_roots(id, directory) VALUES (?, ?)",
            (root_id, str(work_dir.resolve())),
        )
        public_manifest = Manifest.model_validate(v1_manifest).normalized()
        conn.execute(
            "INSERT INTO upload_works(id, root_id, manifest, manifest_path, config_version, source, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (work_id, root_id, json.dumps(public_manifest), None, legacy_cfg_version, None, at, at),
        )
        conn.execute(
            "INSERT INTO upload_units(id, work_id, logical_id, mode, snapshot) VALUES (?,?,?,?,?)",
            (unit_id, work_id, "main", "multipart", json.dumps(public_manifest["upload_units"][0])),
        )
        conn.execute(
            "INSERT INTO assets(id, work_id, root_id, logical_id, relative_path, role, size, mtime_ns) VALUES (?,?,?,?,?,?,?,?)",
            (asset_v1, work_id, root_id, "v1", "first.mp4", "videos", 17, 1000),
        )
        conn.execute(
            "INSERT INTO upload_unit_assets(id, unit_id, asset_id, position) VALUES (?,?,?,?)",
            (uid(), unit_id, asset_v1, 0),
        )
        conn.execute(
            "INSERT INTO upload_targets(id, unit_id, account_id, platform, enabled, options) VALUES (?,?,?,?,?,?)",
            (
                target_id,
                unit_id,
                bili_acct,
                "bilibili",
                1,
                json.dumps({"publish_mode": "self_only"}),
            ),
        )
        conn.execute(
            "INSERT INTO submission_ledger(id, work_id, unit_logical_id, mode, item_key, platform, account_id, current_task_id, round) VALUES (?,?,?,?,?,?,?,?,?)",
            (ledger_id, work_id, "main", "multipart", "group", "bilibili", bili_acct, None, 1),
        )
        conn.execute(
            "INSERT INTO tasks(id, work_id, unit_id, target_id, ledger_id, account_id, previous_task_id, submission_round, status, version, snapshot, execution_type, scheduled_at, max_lateness_seconds, retry_policy, attempt_count, next_attempt_at, current_attempt_id, fence, cancel_requested_at, created_at, updated_at, completed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                task_id,
                work_id,
                unit_id,
                target_id,
                ledger_id,
                bili_acct,
                None,
                1,
                "SUCCEEDED",
                3,
                json.dumps(
                    {
                        "collection_name": "历史合集",
                        "target": {"platform": "bilibili", "account": "bilibili:4242"},
                    }
                ),
                "immediate",
                at,
                86400,
                json.dumps({"max_attempts": 3, "retry_delays_seconds": [30, 120]}),
                1,
                at,
                None,
                1,
                None,
                at,
                at,
                at,
            ),
        )
        conn.execute(
            "UPDATE submission_ledger SET current_task_id=? WHERE id=?", (task_id, ledger_id)
        )
        if with_due_schedule_and_queued_task:
            conn.execute(
                "INSERT INTO submission_ledger(id, work_id, unit_logical_id, mode, item_key, platform, account_id, current_task_id, round) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    queued_ledger_id,
                    work_id,
                    "main",
                    "multipart",
                    "group",
                    "fake",
                    fake_acct,
                    None,
                    1,
                ),
            )
            conn.execute(
                "INSERT INTO tasks(id, work_id, unit_id, target_id, ledger_id, account_id, previous_task_id, submission_round, status, version, snapshot, execution_type, scheduled_at, max_lateness_seconds, retry_policy, attempt_count, next_attempt_at, current_attempt_id, fence, cancel_requested_at, created_at, updated_at, completed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    queued_task_id,
                    work_id,
                    unit_id,
                    target_id,
                    queued_ledger_id,
                    fake_acct,
                    None,
                    1,
                    "QUEUED",
                    1,
                    json.dumps({"target": {"platform": "fake", "account": "fake-default"}}),
                    "immediate",
                    at - 60,
                    86400,
                    json.dumps({"max_attempts": 3, "retry_delays_seconds": [30, 120]}),
                    0,
                    at - 60,
                    None,
                    0,
                    None,
                    at - 60,
                    at - 60,
                    None,
                ),
            )
            conn.execute(
                "UPDATE submission_ledger SET current_task_id=? WHERE id=?",
                (queued_task_id, queued_ledger_id),
            )
            sched_cfg = {
                "name": "日常定时扫描",
                "directory": str(work_dir.parent),
                "kind": "daily",
                "time_of_day": "00:00",
                "timezone": "Asia/Shanghai",
            }
            conn.execute(
                "INSERT INTO schedules(id, version, enabled, config, next_fire_at, created_at) VALUES (?,?,?,?,?,?)",
                (schedule_id, 1, 1, json.dumps(sched_cfg), at - 120, at - 3600),
            )
            conn.execute(
                "INSERT INTO schedule_versions(id, schedule_id, version, config) VALUES (?,?,?,?)",
                (uid(), schedule_id, 1, json.dumps(sched_cfg)),
            )

        conn.execute(
            "INSERT INTO workers(id, boot_id, pid, heartbeat_at, status) VALUES (?,?,?,?,?)",
            (worker_id, "boot-v5", 1234, at - 120, "STOPPED"),
        )
        conn.execute(
            "INSERT INTO attempts(id, task_id, attempt_number, worker_id, status, phase, execution_id, fence, execution, permission_at, handed_off_at, exit_confirmed, host_sequence, result, error, recovery_owner, recovery_generation, recovery_expires, started_at, heartbeat_at, ended_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                attempt_id,
                task_id,
                1,
                worker_id,
                "SUCCEEDED",
                "finished",
                uid(),
                1,
                "{}",
                at,
                at,
                1,
                1,
                json.dumps({"outcome": "succeeded"}),
                None,
                None,
                0,
                None,
                at,
                at,
                at,
            ),
        )
        conn.execute("UPDATE tasks SET current_attempt_id=? WHERE id=?", (attempt_id, task_id))
        conn.execute(
            "INSERT INTO receipts(id, task_id, attempt_id, source, fake, evidence, review_status, last_query_at, query_started_at, query_generation, query_error) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                uid(),
                task_id,
                attempt_id,
                "adapter",
                0,
                json.dumps({"aid": 1001, "bvid": "BV1xx"}),
                None,
                at,
                None,
                0,
                None,
            ),
        )
        conn.execute(
            "INSERT INTO collection_jobs(id, task_id, account_id, name, state, aid, bvid, season_id, match_count, add_sent, error, owner, due) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                uid(),
                task_id,
                bili_acct,
                "历史合集",
                "joined",
                1001,
                "BV1xx",
                888,
                1,
                1,
                None,
                None,
                at,
            ),
        )
        conn.execute(
            "INSERT INTO collection_creations(id, account_id, name, season_id) VALUES (?,?,?,?)",
            (uid(), bili_acct, "历史合集", 888),
        )
        conn.execute(
            "INSERT INTO events(id, aggregate_id, sequence, task_id, attempt_id, type, payload, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (event_id, task_id, 1, task_id, attempt_id, "task.succeeded", "{}", at),
        )
        conn.execute(
            "INSERT INTO outbox_events(id, event_id, published_at) VALUES (?,?,?)",
            (uid(), event_id, at),
        )
        for scope, key, req, status, resp in [
            (
                "POST:/works",
                key_register,
                reg_req,
                201,
                {"work_id": work_id, "root_id": root_id},
            ),
            (
                f"POST:/works/{{work_id}}/submit:{work_id}",
                key_submit,
                sub_req,
                201,
                {"work_id": work_id, "tasks": [{"task_id": task_id, "submission_round": 1}]},
            ),
            (
                f"POST:/tasks/{{task_id}}/resubmit:{task_id}",
                key_resubmit,
                resub_req,
                201,
                {"work_id": work_id, "tasks": [{"task_id": uid(), "submission_round": 2}]},
            ),
            (
                "POST:/submissions",
                key_unified,
                canonical(
                    {"manifest_path": str(work_dir / "upload.yaml"), "asset_root": str(work_dir)}
                ),
                201,
                unified_receipt,
            ),
        ]:
            conn.execute(
                'INSERT INTO idempotency_keys(id, scope, "key", request, http_status, response) VALUES (?,?,?,?,?,?)',
                (uid(), scope, key, req, status, json.dumps(resp)),
            )
        conn.commit()
        if wal_mode:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    # 配套私有目录（支持默认 bilibili-private 或外部 state_root）与全部 5 个 Core 证据/请求子目录
    bili_priv = external_bili_root or (data_dir / "bilibili-private")
    bili_priv.mkdir(parents=True, exist_ok=True)
    (bili_priv / "4242-v1.json").write_text('{"cred":"v5-orig"}', encoding="utf-8")
    for subdir in ("requests", "executions", "maintenance", "queries", "collections"):
        target = data_dir / "core" / subdir
        target.mkdir(parents=True, exist_ok=True)
        (target / f"legacy-{subdir}.json").write_text(
            json.dumps({"subdir": subdir, "v": 5}), encoding="utf-8"
        )
    (data_dir / "engine.json").write_text(
        json.dumps(
            {
                "executable": "D:/legacy-0.2.0/engines/bue-0.2.0/bilibili-upload-engine.exe",
                "build_id": "bue-0.2.0",
                "capabilities_file": "D:/legacy-0.2.0/engines/bue-0.2.0/capabilities.json",
                "state_root": str(bili_priv),
                "allow_self_only": True,
                "allow_hide_in_space": True,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    return {
        "deployment_id": deployment_id,
        "work_id": work_id,
        "task_id": task_id,
        "queued_task_id": queued_task_id if with_due_schedule_and_queued_task else None,
        "bili_acct": bili_acct,
        "inactive_acct": inactive_acct,
        "bili_priv": bili_priv,
        "keys": (key_register, key_submit, key_resubmit, key_unified),
        "unified_receipt": unified_receipt,
    }


def test_portable_offline_validation_active_ops_companion_safety_and_os_exit_lock(
    tmp_path, work_factory
):
    """离线边界验收：非法端口/profile、双引擎重名构建号、空目录 rollback、活跃操作拦截、缺失配套备份拦截与真实 os._exit 断电释放锁。"""
    bundle = tmp_path / "stub-bundle"
    bundle.mkdir()
    home = tmp_path / "stub-home"

    # 1. 非法端口/URL 统一抛出 invalid_arguments（不落入通用 ValueError）
    for bad_url in (
        "http://127.0.0.1:99999",
        "http://127.0.0.1:abc",
        "http://[invalid",
        "http://0.0.0.0:8765",
        "https://127.0.0.1:8765",
    ):
        with pytest.raises(Problem) as url_exc:
            Portable(bundle, home, api_url=bad_url)
        assert url_exc.value.code == "invalid_arguments", bad_url

    # 2. 非法 profile（尾随点号、保留设备名、路径穿越）
    for bad_profile in ("../escape", "dev.", "CON", "NUL", "COM1", "lpt9.txt", ""):
        with pytest.raises(Problem) as prof_exc:
            validate_profile(bad_profile)
        assert prof_exc.value.code == "invalid_arguments", bad_profile

    # 3. 双引擎大小写同名 build_id 与尾点 build_id 被拒绝
    (bundle / "release.json").write_text(
        json.dumps(
            {
                "release": "dup-test",
                "engine_build_id": "Same-Build",
                "baidu_engine_build_id": "same-build",
            }
        ),
        encoding="utf-8",
    )
    mgr = Portable(bundle, home, api_url="http://127.0.0.1:18888")
    with pytest.raises(Problem) as dup_exc:
        mgr.bundle_engines()
    assert dup_exc.value.code == "portable_release"

    # 4. 对空目录误调 rollback 不创建 data/core/ 目录
    empty_data = tmp_path / "never-initialized"
    with pytest.raises(Problem) as rb_empty:
        mgr.rollback(data_dir=empty_data, expected_deployment=uid())
    assert rb_empty.value.code == "rollback_unavailable"
    assert not (empty_data / "core").exists()

    # 5. 非 Worker 活跃操作（account_maintenance / remote_queries / schedule_runs / collection_jobs）阻断升级
    work_dir, v1_manifest = work_factory()
    for label, sql_stmt in [
        (
            "account_maintenance",
            lambda s: (
                "INSERT INTO account_maintenance(id, account_id, kind, status, generation, expected_mid, old_credential_reference, credential_reference, execution, result, error, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    uid(),
                    s["bili_acct"],
                    "renew",
                    "RUNNING",
                    1,
                    "4242",
                    "4242-v1.json",
                    None,
                    "{}",
                    None,
                    None,
                    now(),
                    now(),
                ),
            ),
        ),
        (
            "remote_queries",
            lambda s: (
                "INSERT INTO remote_queries(id, account_id, task_id, status, generation, execution, result, error, started_at, ended_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (uid(), s["bili_acct"], s["task_id"], "RUNNING", 1, "{}", None, None, now(), None),
            ),
        ),
        (
            "collection_jobs",
            lambda s: (
                "UPDATE collection_jobs SET owner='old-worker-1' WHERE task_id=?",
                (s["task_id"],),
            ),
        ),
    ]:
        case_dir = tmp_path / f"active-{label}"
        seeded = _seed_v5_portable_copy(case_dir, work_dir, v1_manifest, wal_mode=False)
        db_path = case_dir / "core" / "core.sqlite3"
        with closing(sqlite3.connect(db_path)) as conn:
            stmt, params = sql_stmt(seeded)
            conn.execute(stmt, params)
            conn.commit()
        before_bytes = db_path.read_bytes()
        with pytest.raises(Problem) as active_exc:
            upgrade_v5_to_v6(Config(case_dir / "core"))
        assert active_exc.value.code == "migration_active_worker", label
        assert db_path.read_bytes() == before_bytes

    # 6. 损坏 engine.json 或缺失外部 state_root 阻断升级；未知 stage 阻断升级；缺失配套备份在替换主库前阻断回退
    corrupt_cfg_dir = tmp_path / "corrupt-engine-json"
    _seed_v5_portable_copy(corrupt_cfg_dir, work_dir, v1_manifest, wal_mode=False)
    (corrupt_cfg_dir / "engine.json").write_text("{broken-json", encoding="utf-8")
    with pytest.raises(Problem) as bad_cfg_exc:
        upgrade_v5_to_v6(Config(corrupt_cfg_dir / "core"))
    assert bad_cfg_exc.value.code == "migration_failed"

    missing_ext_dir = tmp_path / "missing-ext-root"
    _seed_v5_portable_copy(missing_ext_dir, work_dir, v1_manifest, wal_mode=False)
    (missing_ext_dir / "engine.json").write_text(
        json.dumps({"state_root": str(tmp_path / "does-not-exist-root")}), encoding="utf-8"
    )
    with pytest.raises(Problem) as ext_exc:
        upgrade_v5_to_v6(Config(missing_ext_dir / "core"))
    assert ext_exc.value.code == "migration_failed"

    # 6b. 存在 B 站账号时，缺失默认 bilibili-private 仍必须阻断升级；
    #     尚未绑定任何 B 站账号的干净 0.2.0 目录（engine.json 指向尚未创建的默认 bilibili-private）允许正常升级与回退
    missing_default_with_acct = tmp_path / "missing-default-with-acct"
    _seed_v5_portable_copy(missing_default_with_acct, work_dir, v1_manifest, wal_mode=False)
    shutil.rmtree(missing_default_with_acct / "bilibili-private")
    with pytest.raises(Problem) as def_acct_exc:
        upgrade_v5_to_v6(Config(missing_default_with_acct / "core"))
    assert def_acct_exc.value.code == "migration_failed"

    unused_default_root = tmp_path / "unused-default-root"
    unused_dep = uid()
    unused_core = unused_default_root / "core"
    unused_core.mkdir(parents=True, exist_ok=True)
    unused_db = unused_core / "core.sqlite3"
    with closing(sqlite3.connect(unused_db)) as conn:
        conn.executescript(SCHEMA_V5_SQL.read_text(encoding="utf-8"))
        conn.execute(
            "INSERT INTO schema_version(id, version, deployment_id) VALUES ('core', 5, ?)",
            (unused_dep,),
        )
        conn.execute(
            "INSERT INTO accounts(id, platform, reference, display_name, status, "
            "concurrency_limit, enabled, version) "
            "VALUES (?, 'fake', 'fake-default', 'Fake Account', 'ACTIVE', 2, 1, 1)",
            (uid(),),
        )
        conn.commit()
    (unused_default_root / "engine.json").write_text(
        json.dumps(
            {
                "executable": "D:/legacy-0.2.0/engines/bue-0.2.0-dev7/bilibili-upload-engine.exe",
                "build_id": "bue-0.2.0-dev7",
                "capabilities_file": "D:/legacy-0.2.0/engines/bue-0.2.0-dev7/capabilities.json",
                "state_root": str(unused_default_root / "bilibili-private").lower(),
                "allow_self_only": True,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    up_unused = upgrade_v5_to_v6(Config(unused_core))
    assert up_unused["status"] == "upgraded"
    assert up_unused["deployment_id"] == unused_dep
    rb_unused = rollback_v5_upgrade(Config(unused_core), expected_deployment=unused_dep)
    assert rb_unused["status"] == "rolled_back"
    assert inspect_database(unused_db)["status"] == "v5_upgradeable"

    missing_bkp_dir = tmp_path / "missing-companion-backup"
    _seed_v5_portable_copy(missing_bkp_dir, work_dir, v1_manifest, wal_mode=False)
    upgrade_v5_to_v6(Config(missing_bkp_dir / "core"))
    state_file = missing_bkp_dir / "core" / "migration-state.json"
    state = json.loads(state_file.read_text(encoding="utf-8"))
    # 删除其中一项配套文件备份
    first_file_bkp = next(
        Path(item["backup"]) for item in state["companion_backups"] if item["kind"] == "file"
    )
    first_file_bkp.unlink()
    with pytest.raises(Problem) as bkp_exc:
        rollback_v5_upgrade(Config(missing_bkp_dir / "core"))
    assert bkp_exc.value.code == "rollback_unavailable"
    # 数据库未被替换，仍保持完好的 v8
    assert inspect_database(missing_bkp_dir / "core" / "core.sqlite3")["status"] == "v8_current"

    # 7. 真实子进程 os._exit(77) 在 db_upgraded 后强行中止：OS 内核立即释放 migration.lock，后续 upgrade 幂等收尾成功！
    crash_dir = tmp_path / "real-os-exit-crash"
    seeded_crash = _seed_v5_portable_copy(crash_dir, work_dir, v1_manifest, wal_mode=True)
    crash_script = (
        "import os, sys; from pathlib import Path; "
        "from upload_platform.config import Config; "
        "from upload_platform.infrastructure.migration import upgrade_v5_to_v6; "
        "upgrade_v5_to_v6(Config(Path(sys.argv[1])), fault=lambda s: os._exit(77) if s == 'after_db_upgraded' else None)"
    )
    crashed = subprocess.run(
        [sys.executable, "-B", "-c", crash_script, str(crash_dir / "core")],
        capture_output=True,
        timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert crashed.returncode == 77, crashed.stderr
    # 立即执行收尾绝不报 migration_busy！
    finalized = upgrade_v5_to_v6(Config(crash_dir / "core"))
    assert finalized["status"] == "finalized"
    assert finalized["deployment_id"] == seeded_crash["deployment_id"]


@pytest.mark.skipif(
    not BAIDU_RELEASE_DIR,
    reason="requires BAIDU_RELEASE_ENGINE_DIR pointing to production bdu-0.2.0 release directory",
)
def test_baidu_release_engine_capabilities_inspection(tmp_path):
    release_dir = Path(BAIDU_RELEASE_DIR)
    caps = baidu_engine_capabilities(release_dir, "bdu-0.2.0")
    assert caps["engine_build_id"] == "bdu-0.2.0"
    assert caps["protocol_version"] == 1
    assert caps["fixture_mode"] is False
    assert caps["supervised_exec"] is True
    assert caps["verified_supervised_exec"] is True  # 2026-12-12 已通过 Gate 1 完整应用真号实证
    assert (
        caps["verified_rapid_upload_return_type_2"] is False
    )  # 未触发真实服务端秒传，保持诚实 false
    assert caps["chunk_concurrency"] == 1
    assert caps["implemented_conflict_fail"] is True
    assert caps["implemented_zero_byte"] is True
    assert caps["implemented_empty_dir"] is True
    assert caps["login_interaction"] == {
        "version": 1,
        "modes": ["machine"],
        "image_type": "image/png",
    }

    cli_out = subprocess.check_output(
        [
            sys.executable,
            "-B",
            "-m",
            "upload_platform.portable",
            "--inspect-baidu-engine",
            str(release_dir),
            "--baidu-build-id",
            "bdu-0.2.0",
        ],
        encoding="utf-8",
        timeout=15,
    )
    assert json.loads(cli_out) == caps

    with pytest.raises(Problem) as fixture_exc:
        baidu_engine_capabilities(release_dir, "bdu-0.2.0-fixture")
    assert fixture_exc.value.code == "portable_startup"

    tampered = tmp_path / "tampered-engine"
    shutil.copytree(release_dir, tampered)
    (tampered / "capabilities.json").write_text('{"engine_build_id":"other"}', encoding="utf-8")
    with pytest.raises(Problem) as tampered_exc:
        baidu_engine_capabilities(tampered, "bdu-0.2.0")
    assert tampered_exc.value.code == "portable_engine"


@pytest.mark.skipif(
    not BAIDU_RELEASE_DIR,
    reason="requires BAIDU_RELEASE_ENGINE_DIR pointing to production bdu-0.2.0 release directory",
)
def test_ab_simultaneous_profile_isolation_and_bundle_swap_with_real_baidu_engine(tmp_path):
    """A34 + A20：默认 MuMu profile 与 dev-a 同时运行互不干扰、同 profile 错传端口立即冲突、支持换程序目录重开。"""
    release_dir = Path(BAIDU_RELEASE_DIR)
    local_appdata = tmp_path / "localappdata"
    bundle_b = _stage_local_portable_bundle(
        tmp_path / "bundle-b", release_name="p5-mumu-b", baidu_engine_dir=release_dir
    )
    bundle_a = _stage_local_portable_bundle(
        tmp_path / "bundle-a", release_name="p5-dev-a", baidu_engine_dir=release_dir
    )
    bundle_a_v2 = _stage_local_portable_bundle(
        tmp_path / "bundle-a-v2", release_name="p5-dev-a-v2", baidu_engine_dir=release_dir
    )
    data_b = tmp_path / "data-b"
    data_a = tmp_path / "data-a"
    port_b = _free_port()
    port_a = _free_port()
    while port_a == port_b:
        port_a = _free_port()
    wrong_port = _free_port()
    while wrong_port in (port_a, port_b):
        wrong_port = _free_port()
    url_b = f"http://127.0.0.1:{port_b}"
    url_a = f"http://127.0.0.1:{port_a}"
    wrong_url = f"http://127.0.0.1:{wrong_port}"

    home_b = local_appdata / "fileUploadPlatform" / "MuMu"
    home_a = local_appdata / "fileUploadPlatform" / "dev-a"
    log_b, log_a = home_b / "control.log", home_a / "control.log"
    # 配置名无效时不选日志。有效配置下的端口和部署编号错误留在本配置。
    for bad_profile in ("../escape", "CON", "dev."):
        bad = _run_control(
            bundle_a,
            "start",
            data_a,
            local_appdata=local_appdata,
            profile=bad_profile,
            api_url=url_a,
            expected_code=2,
        )
        assert bad["code"] == "invalid_arguments"
        assert bad["control_log"] is None
    assert not home_b.parent.exists()
    bad_port = _run_control(
        bundle_a,
        "start",
        data_a,
        local_appdata=local_appdata,
        profile="dev-a",
        api_url="http://127.0.0.1:99999",
        expected_code=2,
    )
    assert bad_port["code"] == "invalid_arguments"
    assert bad_port["control_log"] == str(log_a) and not home_b.exists()
    for profile, bundle, data, log, other in (
        (None, bundle_b, data_b, log_b, log_a),
        ("dev-a", bundle_a, data_a, log_a, log_b),
    ):
        original = other.read_bytes()
        offset = log.stat().st_size if log.exists() else 0
        missing = _run_control(
            bundle, "stop", data, local_appdata=local_appdata, profile=profile, expected_code=2
        )
        assert missing["code"] == "invalid_arguments" and missing["control_log"] == str(log)
        entry = json.loads(log.read_bytes()[offset:])
        assert {key: entry[key] for key in missing} == missing
        assert other.read_bytes() == original

    try:
        # 省略 --profile 默认使用 MuMu home，验证默认路径与 dev-a 并存隔离
        started_b = _run_control(
            bundle_b,
            "start",
            data_b,
            local_appdata=local_appdata,
            api_url=url_b,
        )
        assert started_b["status"] == "started" and started_b["started_roles"] == [
            "server",
            "worker",
        ]
        assert started_b["profile"] == "MuMu" and started_b["worker_enabled"] is True
        dep_b = started_b["deployment_id"]

        started_a = _run_control(
            bundle_a,
            "start",
            data_a,
            local_appdata=local_appdata,
            profile="dev-a",
            api_url=url_a,
        )
        assert started_a["status"] == "started" and started_a["started_roles"] == [
            "server",
            "worker",
        ]
        dep_a = started_a["deployment_id"]
        assert dep_a != dep_b

        assert started_b["control_log"] == str(log_b) and started_a["control_log"] == str(log_a)
        assert (data_b / "baidu-private").is_dir() and (data_a / "baidu-private").is_dir()

        mgr_b = Portable(bundle_b, home_b, api_url=url_b)
        mgr_a = Portable(bundle_a, home_a, api_url=url_a)
        rec_b_server = mgr_b.record("server", dep_b, data_b)
        rec_b_worker = mgr_b.record("worker", dep_b, data_b)
        rec_a_server = mgr_a.record("server", dep_a, data_a)
        rec_a_worker = mgr_a.record("worker", dep_a, data_a)
        assert rec_b_server and rec_b_worker and rec_a_server and rec_a_worker
        assert rec_a_server["pid"] != rec_b_server["pid"]
        assert rec_a_worker["pid"] != rec_b_worker["pid"]

        # 两套实例同时健康，报告生产引擎 bdu-0.2.0 且 verified_execution 为 true（Gate 1 已实证）
        for url, dep in ((url_b, dep_b), (url_a, dep_a)):
            with httpx.Client(base_url=url, trust_env=False, timeout=5) as client:
                health = client.get(
                    "/api/v1/system/health", headers={"X-Upload-Platform-Client": "cli-v1"}
                )
                assert health.status_code == 200
                body = health.json()
                assert body["deployment_id"] == dep and any(w["active"] for w in body["workers"])

                platforms = client.get(
                    "/api/v1/platforms", headers={"X-Upload-Platform-Client": "cli-v1"}
                ).json()["items"]
                baidu = next(item for item in platforms if item["id"] == "baidu")
                assert baidu["enabled"] is True and baidu["engine_build"] == "bdu-0.2.0"
                assert baidu["capabilities"]["login"] is True
                assert baidu["capabilities"]["file_set"] is True
                assert baidu["capabilities"]["empty_dir"] is True
                assert baidu["capabilities"]["zero_byte"] is True
                assert baidu["capabilities"]["conflict_fail"] is True
                assert baidu["capabilities"]["remote_query"] is True
                assert baidu["capabilities"]["verified_execution"] is True

                assert client.get("/upload").status_code == 200

        # 同 profile 错传 --api-url 立即报退出码 4 (portable_conflict)，不白等 30 秒超时
        t0 = time.monotonic()
        wrong_port_start = _run_control(
            bundle_a,
            "start",
            data_a,
            local_appdata=local_appdata,
            profile="dev-a",
            api_url=wrong_url,
            expected=dep_a,
            expected_code=4,
        )
        assert wrong_port_start["code"] == "portable_conflict"
        assert time.monotonic() - t0 < 10
        wrong_port_stop = _run_control(
            bundle_a,
            "stop",
            data_a,
            local_appdata=local_appdata,
            profile="dev-a",
            api_url=wrong_url,
            expected=dep_a,
            expected_code=4,
        )
        assert wrong_port_stop["code"] == "portable_conflict"

        # 停止 dev-a 绝不影响默认 MuMu 实例
        assert (
            _run_control(
                bundle_a,
                "stop",
                data_a,
                local_appdata=local_appdata,
                profile="dev-a",
                api_url=url_a,
                expected=dep_a,
            )["status"]
            == "stopped"
        )
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", port_a))
        assert mgr_b.record("server", dep_b, data_b) == rec_b_server
        assert mgr_b.record("worker", dep_b, data_b) == rec_b_worker
        assert mgr_b.health(dep_b)["deployment_id"] == dep_b

        # A20：切换解压目录到 bundle-a-v2 重开同一数据目录，配置指向新包且部署编号保持
        swapped = _run_control(
            bundle_a_v2,
            "start",
            data_a,
            local_appdata=local_appdata,
            profile="dev-a",
            api_url=url_a,
            expected=dep_a,
        )
        assert swapped["status"] == "started" and swapped["deployment_id"] == dep_a
        baidu_cfg = json.loads((data_a / "baidu-engine.json").read_text(encoding="utf-8"))
        assert Path(baidu_cfg["executable"]).is_relative_to(bundle_a_v2)

        # 干净退出两套实例
        assert (
            _run_control(
                bundle_a_v2,
                "stop",
                data_a,
                local_appdata=local_appdata,
                profile="dev-a",
                api_url=url_a,
                expected=dep_a,
            )["status"]
            == "stopped"
        )
        assert (
            _run_control(
                bundle_b,
                "stop",
                data_b,
                local_appdata=local_appdata,
                api_url=url_b,
                expected=dep_b,
            )["status"]
            == "stopped"
        )
        for log, dep in ((log_b, dep_b), (log_a, dep_a)):
            entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
            assert all(item["control_log"] == str(log) for item in entries)
            assert [(item["status"], item["deployment_id"]) for item in entries if item["ok"]] == [
                ("started", dep),
                ("stopped", dep),
            ] * (2 if log == log_a else 1)
    finally:
        _cleanup_isolated_profiles(local_appdata)


@pytest.mark.skipif(
    not BAIDU_RELEASE_DIR,
    reason="requires BAIDU_RELEASE_ENGINE_DIR pointing to production bdu-0.2.0 release directory",
)
def test_v5_copy_db_portable_upgrade_rehearsal_a31_a33_and_rollback(tmp_path, work_factory):
    """A21 + A31 + A33 + §12.1 副本演练禁 Worker：完整覆盖 WAL v5 副本升级、核心证据快照、崩溃收尾、回退、--no-worker 演练与三路 POST 重放。"""
    release_dir = Path(BAIDU_RELEASE_DIR)
    local_appdata = tmp_path / "localappdata"
    bundle = _stage_local_portable_bundle(
        tmp_path / "bundle-v6", release_name="p5-v6-release", baidu_engine_dir=release_dir
    )
    port = _free_port()
    port_a = _free_port()
    while port_a == port:
        port_a = _free_port()
    url = f"http://127.0.0.1:{port}"
    url_a = f"http://127.0.0.1:{port_a}"
    profile = "rehearsal-b"

    try:
        # 1. A21 负向：v1 库、缺表 v4-like 库、随机字节损坏库均被 upgrade 拒开且原库字节零改动
        for kind, maker in [
            (
                "v1",
                lambda p: sqlite3.connect(p).executescript(
                    SCHEMA_V1_SQL.read_text(encoding="utf-8")
                    + "\nINSERT INTO schema_version(id, version) VALUES ('core', 1);"
                ),
            ),
            (
                "v4-like",
                lambda p: sqlite3.connect(p).executescript(
                    "CREATE TABLE schema_version(id TEXT PRIMARY KEY, version INTEGER, deployment_id TEXT);"
                    f"INSERT INTO schema_version VALUES ('core', 4, '{uid()}');"
                ),
            ),
            ("corrupt", lambda p: p.write_bytes(b"NOT_A_VALID_SQLITE_DATABASE_0123456789")),
        ]:
            bad_dir = tmp_path / f"bad-{kind}"
            bad_db = bad_dir / "core" / "core.sqlite3"
            bad_db.parent.mkdir(parents=True)
            conn = maker(bad_db)
            if isinstance(conn, sqlite3.Connection):
                conn.commit()
                conn.close()
            raw_before = bad_db.read_bytes()
            resp = _run_control(
                bundle,
                "upgrade",
                bad_dir,
                local_appdata=local_appdata,
                profile=profile,
                api_url=url,
                expected_code=1,
            )
            assert resp["code"] == "unsupported_database", kind
            assert bad_db.read_bytes() == raw_before

        # 2. 构造完整 WAL 模式的 0.2.0(v5) 副本（含外部 state_root、allow_hide_in_space、5 个 Core 证据子目录、到期定时与排队任务）
        work_dir, v1_manifest = work_factory()
        data = tmp_path / "b-copy-data"
        ext_bili_priv = tmp_path / "external-bili-private"
        seeded = _seed_v5_portable_copy(
            data,
            work_dir,
            v1_manifest,
            external_bili_root=ext_bili_priv,
            with_due_schedule_and_queued_task=True,
            wal_mode=True,
        )
        dep = seeded["deployment_id"]
        db_file = data / "core" / "core.sqlite3"
        raw_v5_bytes = db_file.read_bytes()

        # 2a. 未升级的 v5 库调用 start 必须拒绝且保持原库字节零修改
        refused = _run_control(
            bundle,
            "start",
            data,
            local_appdata=local_appdata,
            profile=profile,
            api_url=url,
            expected=dep,
            expected_code=1,
        )
        assert refused["code"] == "portable_database" and "upgrade" in refused["message"]
        assert db_file.read_bytes() == raw_v5_bytes

        # 2b. 模拟升级在 SQL 提交后、配套配置收尾前中断（真实子进程 os._exit）
        crash_script = (
            "import os, sys; from pathlib import Path; "
            "from upload_platform.config import Config; "
            "from upload_platform.infrastructure.migration import upgrade_v5_to_v6; "
            "upgrade_v5_to_v6(Config(Path(sys.argv[1])), fault=lambda s: os._exit(77) if s == 'after_db_upgraded' else None)"
        )
        crashed = subprocess.run(
            [sys.executable, "-B", "-c", crash_script, str(data / "core")],
            capture_output=True,
            timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        assert crashed.returncode == 77

        # 中断状态下直接 start 必须被 migration_incomplete 拦下，绝不启动 Server/Worker
        blocked_start = _run_control(
            bundle,
            "start",
            data,
            local_appdata=local_appdata,
            profile=profile,
            api_url=url,
            expected=dep,
            expected_code=1,
        )
        assert blocked_start["code"] == "migration_incomplete"
        home = local_appdata / "fileUploadPlatform" / profile
        assert not (home / "server.json").exists() and not (home / "worker.json").exists()

        # 通过便携入口 upgrade 安全收尾中断迁移并生成 baidu-engine.json
        finalized = _run_control(
            bundle,
            "upgrade",
            data,
            local_appdata=local_appdata,
            profile=profile,
            api_url=url,
            expected=dep,
        )
        assert finalized["status"] == "finalized" and finalized["deployment_id"] == dep
        assert (data / "baidu-engine.json").is_file()

        # 2c. 升级后尚无新业务写入时，篡改配套文件与 Core 证据子目录后执行 rollback，验证全部原子复原且清除新建配置/空目录
        (data / "engine.json").write_text('{"mutated":true}', encoding="utf-8")
        (ext_bili_priv / "4242-v1.json").write_text('{"cred":"mutated"}', encoding="utf-8")
        (data / "core" / "executions" / "legacy-executions.json").write_text(
            '{"mutated":true}', encoding="utf-8"
        )
        rolled = _run_control(
            bundle,
            "rollback",
            data,
            local_appdata=local_appdata,
            profile=profile,
            api_url=url,
            expected=dep,
        )
        assert rolled["status"] == "rolled_back" and rolled["deployment_id"] == dep
        assert inspect_database(db_file)["status"] == "v5_upgradeable"
        assert not (data / "baidu-engine.json").exists()
        assert not (data / "baidu-private").exists()
        restored_engine = json.loads((data / "engine.json").read_text(encoding="utf-8"))
        assert restored_engine["build_id"] == "bue-0.2.0"
        assert restored_engine["allow_hide_in_space"] is True
        assert restored_engine["state_root"] == str(ext_bili_priv)
        assert json.loads((ext_bili_priv / "4242-v1.json").read_text(encoding="utf-8")) == {
            "cred": "v5-orig"
        }
        assert json.loads(
            (data / "core" / "executions" / "legacy-executions.json").read_text(encoding="utf-8")
        ) == {"subdir": "executions", "v": 5}

        # 3. 正式通过便携入口一步升级 v5 -> v6
        upgraded = _run_control(
            bundle,
            "upgrade",
            data,
            local_appdata=local_appdata,
            profile=profile,
            api_url=url,
            expected=dep,
        )
        assert upgraded["status"] == "upgraded" and upgraded["deployment_id"] == dep
        assert existing_deployment(db_file) == dep
        assert (data / "baidu-engine.json").is_file()
        with closing(sqlite3.connect(db_file.as_uri() + "?mode=ro", uri=True)) as conn:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(accounts)").fetchall()}
            assert "status" not in cols and "preferences" in cols
            assert (
                conn.execute(
                    "SELECT enabled FROM accounts WHERE id=?", (seeded["inactive_acct"],)
                ).fetchone()[0]
                == 0
            )
            assert conn.execute("SELECT count(*) FROM collection_jobs").fetchone()[0] == 1
            assert conn.execute("SELECT count(*) FROM collection_creations").fetchone()[0] == 1
            initial_work_count = conn.execute("SELECT count(*) FROM upload_works").fetchone()[0]
            initial_task_count = conn.execute("SELECT count(*) FROM tasks").fetchone()[0]

        # 4. --no-worker 必须拒绝用于默认 MuMu 配置（退出码 2）
        bad_noworker = _run_control(
            bundle,
            "start",
            data,
            local_appdata=local_appdata,
            api_url=url,
            expected=dep,
            no_worker=True,
            expected_code=2,
        )
        assert bad_noworker["code"] == "invalid_arguments"

        # 5. 移走原件，以 §12.1 演练安全模式（--no-worker）启动副本 API：禁 Worker、禁定时派发、验收 A33
        moved_dir = work_dir.with_name(work_dir.name + "-moved")
        work_dir.rename(moved_dir)
        start_resp = _run_control(
            bundle,
            "start",
            data,
            local_appdata=local_appdata,
            profile=profile,
            api_url=url,
            expected=dep,
            no_worker=True,
        )
        assert start_resp["status"] == "started" and start_resp["deployment_id"] == dep
        assert start_resp["started_roles"] == ["server"] and start_resp["worker_enabled"] is False
        assert not (home / "worker.json").exists()

        # 等待短暂时间确认无 Worker 领单或定时派发
        time.sleep(0.8)
        with closing(sqlite3.connect(db_file.as_uri() + "?mode=ro", uri=True)) as conn:
            assert conn.execute("SELECT count(*) FROM schedule_runs").fetchone()[0] == 0
            assert (
                conn.execute(
                    "SELECT status FROM tasks WHERE id=?", (seeded["queued_task_id"],)
                ).fetchone()[0]
                == "QUEUED"
            )

        # 运行中执行 upgrade 或 rollback 返回退出码 4 (migration_active_worker)
        assert (
            _run_control(
                bundle,
                "upgrade",
                data,
                local_appdata=local_appdata,
                profile=profile,
                api_url=url,
                expected=dep,
                expected_code=4,
            )["code"]
            == "migration_active_worker"
        )
        assert (
            _run_control(
                bundle,
                "rollback",
                data,
                local_appdata=local_appdata,
                profile=profile,
                api_url=url,
                expected=dep,
                expected_code=4,
            )["code"]
            == "migration_active_worker"
        )

        key_reg, key_sub, key_resub, key_unified = seeded["keys"]
        headers = {
            "X-Upload-Platform-Client": "cli-v1",
            "X-Upload-Platform-Deployment": dep,
        }
        with httpx.Client(
            base_url=url + "/api/v1", headers=headers, trust_env=False, timeout=10
        ) as client:
            health_workers = client.get("/system/health").json()["workers"]
            assert not any(w["active"] for w in health_workers)

            # A33 路由 1/2/3 原键重放（原件已移走！）
            r1 = client.post(
                "/works",
                headers={"Idempotency-Key": key_reg},
                json={"directory": str(work_dir), "manifest": v1_manifest},
            )
            assert r1.status_code == 201 and r1.json()["work_id"] == seeded["work_id"]

            r2 = client.post(
                f"/works/{seeded['work_id']}/submit",
                headers={"Idempotency-Key": key_sub},
                json={"directory": str(work_dir), "manifest": v1_manifest},
            )
            assert r2.status_code == 201 and r2.json()["tasks"][0]["task_id"] == seeded["task_id"]

            r3 = client.post(
                f"/tasks/{seeded['task_id']}/resubmit",
                headers={"Idempotency-Key": key_resub},
                json={"directory": str(work_dir), "manifest": v1_manifest},
            )
            assert r3.status_code == 201 and r3.json()["tasks"][0]["submission_round"] == 2

            # 同键不同输入仍返回 409 idempotency_conflict
            altered = deepcopy(v1_manifest)
            altered["work"]["title"] = "篡改标题"
            conflict = client.post(
                "/works",
                headers={"Idempotency-Key": key_reg},
                json={"directory": str(work_dir), "manifest": altered},
            )
            assert conflict.status_code == 409 and conflict.json()["code"] == "idempotency_conflict"

            # GET /submissions/result 与 GET /submissions/status 完整查回历史回执与合集归集状态
            got = client.get("/submissions/result", headers={"Idempotency-Key": key_unified})
            assert got.status_code == 200 and got.json() == seeded["unified_receipt"]
            st = client.get("/submissions/status", headers={"Idempotency-Key": key_unified})
            assert st.status_code == 200
            st_body = st.json()
            assert st_body["work_id"] == seeded["work_id"]
            assert st_body["tasks"][0]["task_id"] == seeded["task_id"]
            assert st_body["tasks"][0]["posting"] == "SUCCEEDED"
            assert st_body["tasks"][0]["aid"] == 1001
            assert st_body["tasks"][0]["bvid"] == "BV1xx"
            assert st_body["tasks"][0]["collection"]["season_id"] == 888

        # 确认三路重放零新增 upload_works / tasks 记录
        with closing(sqlite3.connect(db_file.as_uri() + "?mode=ro", uri=True)) as conn:
            assert (
                conn.execute("SELECT count(*) FROM upload_works").fetchone()[0]
                == initial_work_count
            )
            assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == initial_task_count

        # A31：独立新实例 A 查不到 B 的历史幂等键（404），重新提交同一作品会新建独立任务
        moved_dir.rename(work_dir)
        data_a = tmp_path / "fresh-a-data"
        start_a = _run_control(
            bundle,
            "start",
            data_a,
            local_appdata=local_appdata,
            profile="dev-a-a31",
            api_url=url_a,
            no_worker=True,
        )
        dep_a = start_a["deployment_id"]
        with httpx.Client(
            base_url=url_a + "/api/v1",
            headers={"X-Upload-Platform-Client": "cli-v1", "X-Upload-Platform-Deployment": dep_a},
            trust_env=False,
            timeout=10,
        ) as client_a:
            assert (
                client_a.get(
                    "/submissions/result", headers={"Idempotency-Key": key_unified}
                ).status_code
                == 404
            )
            new_reg = client_a.post(
                "/works",
                headers={"Idempotency-Key": uid()},
                json={"directory": str(work_dir), "manifest": v1_manifest},
            )
            assert new_reg.status_code == 201 and new_reg.json()["work_id"] == seeded["work_id"]
            new_sub = client_a.post(
                f"/works/{seeded['work_id']}/submit",
                headers={"Idempotency-Key": uid()},
                json={"directory": str(work_dir), "manifest": v1_manifest},
            )
            assert new_sub.status_code == 201 and len(new_sub.json()["tasks"]) == 1
            assert new_sub.json()["tasks"][0]["task_id"] != seeded["task_id"]

        assert (
            _run_control(
                bundle,
                "stop",
                data_a,
                local_appdata=local_appdata,
                profile="dev-a-a31",
                api_url=url_a,
                expected=dep_a,
            )["status"]
            == "stopped"
        )
        assert (
            _run_control(
                bundle,
                "stop",
                data,
                local_appdata=local_appdata,
                profile=profile,
                api_url=url,
                expected=dep,
            )["status"]
            == "stopped"
        )

        # 6. 仅演练 API 读查与重放未改库，若此时再写入一条新业务记录，rollback 必须被 rollback_blocked 拦截！
        with closing(sqlite3.connect(db_file)) as conn:
            conn.execute(
                "INSERT INTO accounts(id, platform, reference, display_name, concurrency_limit, remote_user_id, credential_reference, enabled, version, preferences) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (uid(), "baidu", "baidu:999", "新百度号", 1, "999", "999-v1.json", 1, 1, "{}"),
            )
            conn.commit()
        blocked_rb = _run_control(
            bundle,
            "rollback",
            data,
            local_appdata=local_appdata,
            profile=profile,
            api_url=url,
            expected=dep,
            expected_code=1,
        )
        assert blocked_rb["code"] == "rollback_blocked"
    finally:
        _cleanup_isolated_profiles(local_appdata)


def test_build_windows_zip_rejects_fixture_and_incomplete_baidu_inputs(tmp_path):
    """核验 build_windows_zip.ps1 在离线参数校验阶段拒绝 fixture、尾点构建号与缺失依赖许可证。"""
    script = REPO_ROOT / "tools" / "build_windows_zip.ps1"
    out_dir = tmp_path / "out"
    fake_engine = tmp_path / "eng"
    fake_engine.mkdir()
    (fake_engine / "baidu-upload-engine.exe").write_bytes(b"MZ")
    (fake_engine / "capabilities.json").write_text("{}", encoding="utf-8")
    fake_notices = tmp_path / "notices"
    fake_notices.mkdir()

    for bad_id in ("bdu-0.2.0-fixture", "bdu-0.2.0."):
        res = subprocess.run(
            [
                "pwsh",
                "-NoProfile",
                "-File",
                str(script),
                "-OutputDirectory",
                str(out_dir),
                "-BaiduEngineDirectory",
                str(fake_engine),
                "-BaiduEngineNoticesDirectory",
                str(fake_notices),
                "-BaiduEngineBuildId",
                bad_id,
                "-BaiduEngineSourceRevision",
                "0" * 40,
            ],
            capture_output=True,
            encoding="utf-8",
            timeout=30,
        )
        assert res.returncode != 0
        assert "Portable Baidu packaging" in (res.stdout + res.stderr)

    # 有基础 4 文件但缺少 dependency-licenses.json 仍被拒绝
    for name in ("ENGINE.md", "LICENSE", "NOTICE", "Cargo.lock"):
        (fake_notices / name).write_text("placeholder", encoding="utf-8")
    res_dep = subprocess.run(
        [
            "pwsh",
            "-NoProfile",
            "-File",
            str(script),
            "-OutputDirectory",
            str(out_dir),
            "-BaiduEngineDirectory",
            str(fake_engine),
            "-BaiduEngineNoticesDirectory",
            str(fake_notices),
            "-BaiduEngineBuildId",
            "bdu-0.2.0",
            "-BaiduEngineSourceRevision",
            "a" * 40,
        ],
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    assert res_dep.returncode != 0
    assert "Missing Baidu engine notice: dependency-licenses.json" in (
        res_dep.stdout + res_dep.stderr
    )

    # Google Drive 第三引擎离线参数校验同样拒绝 fixture 构建号与缺失 dependency-licenses.json
    fake_gd_engine = tmp_path / "gd_eng"
    fake_gd_engine.mkdir()
    (fake_gd_engine / "gdrive-upload-engine.exe").write_bytes(b"MZ")
    (fake_gd_engine / "capabilities.json").write_text("{}", encoding="utf-8")
    fake_gd_notices = tmp_path / "gd_notices"
    fake_gd_notices.mkdir()
    res_gd_bad = subprocess.run(
        [
            "pwsh",
            "-NoProfile",
            "-File",
            str(script),
            "-OutputDirectory",
            str(out_dir),
            "-GdriveEngineDirectory",
            str(fake_gd_engine),
            "-GdriveEngineNoticesDirectory",
            str(fake_gd_notices),
            "-GdriveEngineBuildId",
            "gdu-0.1.0-fixture",
            "-GdriveEngineSourceRevision",
            "0" * 40,
        ],
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    assert res_gd_bad.returncode != 0
    assert "Portable Google Drive packaging" in (res_gd_bad.stdout + res_gd_bad.stderr)

    for name in ("ENGINE.md", "LICENSE", "NOTICE", "Cargo.lock"):
        (fake_gd_notices / name).write_text("placeholder", encoding="utf-8")
    res_gd_dep = subprocess.run(
        [
            "pwsh",
            "-NoProfile",
            "-File",
            str(script),
            "-OutputDirectory",
            str(out_dir),
            "-GdriveEngineDirectory",
            str(fake_gd_engine),
            "-GdriveEngineNoticesDirectory",
            str(fake_gd_notices),
            "-GdriveEngineBuildId",
            "gdu-0.1.0",
            "-GdriveEngineSourceRevision",
            "b" * 40,
        ],
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    assert res_gd_dep.returncode != 0
    assert "Missing Google Drive engine notice: dependency-licenses.json" in (
        res_gd_dep.stdout + res_gd_dep.stderr
    )


@pytest.mark.skipif(
    not (BAIDU_RELEASE_DIR and BUE_RELEASE_DIR), reason="requires both release engines"
)
def test_p5_v6_real_copy_drill_upgrade_start_verify_stop_rollback(tmp_path):
    """端到端回归：真实 credentials 子目录布局 + 整目录复制到新目录演练 upgrade → start --no-worker → stop → rollback。"""
    schema_v6_sql = Path(__file__).resolve().parents[1] / "fixtures" / "schema-v6.sql"
    bundle = _stage_local_portable_bundle(
        tmp_path / "bundle",
        release_name="dual-v6-copy-drill",
        baidu_engine_dir=Path(BAIDU_RELEASE_DIR),
    )
    release = bundle / "release.json"
    manifest = json.loads(release.read_text(encoding="utf-8"))
    bili_src = Path(BUE_RELEASE_DIR)
    manifest["engine_build_id"] = json.loads(
        (bili_src / "capabilities.json").read_text(encoding="utf-8")
    )["engine_build_id"]
    release.write_text(json.dumps(manifest), encoding="utf-8")
    bili_dest = bundle / "engines" / manifest["engine_build_id"]
    bili_dest.mkdir(parents=True, exist_ok=True)
    for name in ("capabilities.json", "bilibili-upload-engine.exe"):
        shutil.copy2(bili_src / name, bili_dest / name)

    # 1. 构造含真实双平台账号与 credentials 子目录的“生产” v6 工作区
    prod_dir = tmp_path / "prod" / "upload-platform"
    prod_core = prod_dir / "core"
    prod_core.mkdir(parents=True)
    dep = uid()
    bili_ref = "290742778-d24ad7b9-82ad-4a0d-a8a3-89c3ad722011.json"
    baidu_ref = "1516492853-e61a0c3f-5edb-48b7-b8ef-5cc0b374b91e.json"
    with closing(sqlite3.connect(prod_core / "core.sqlite3")) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(schema_v6_sql.read_text(encoding="utf-8"))
        conn.execute(
            "INSERT INTO schema_version(id, version, deployment_id) VALUES ('core', 6, ?)",
            (dep,),
        )
        conn.execute(
            "INSERT INTO accounts(id, platform, reference, display_name, concurrency_limit, remote_user_id, credential_reference, enabled, version, preferences) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (uid(), "fake", "fake-default", "Fake Account", 1, None, None, 1, 1, "{}"),
        )
        conn.execute(
            "INSERT INTO accounts(id, platform, reference, display_name, concurrency_limit, remote_user_id, credential_reference, enabled, version, preferences) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                uid(),
                "bilibili",
                "bilibili:290742778",
                "真实B站号",
                3,
                "290742778",
                bili_ref,
                1,
                1,
                "{}",
            ),
        )
        conn.execute(
            "INSERT INTO accounts(id, platform, reference, display_name, concurrency_limit, remote_user_id, credential_reference, enabled, version, preferences) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                uid(),
                "baidu",
                "baidu:1516492853",
                "真实百度号",
                1,
                "1516492853",
                baidu_ref,
                1,
                1,
                '{"default_remote_directory":"/"}',
            ),
        )
        conn.commit()

    prod_bili_priv = prod_dir / "bilibili-private"
    prod_baidu_priv = prod_dir / "baidu-private"
    (prod_bili_priv / "credentials").mkdir(parents=True)
    (prod_baidu_priv / "credentials").mkdir(parents=True)
    (prod_bili_priv / "credentials" / bili_ref).write_text('{"bili":"prod-v6"}', encoding="utf-8")
    (prod_baidu_priv / "credentials" / baidu_ref).write_text(
        '{"baidu":"prod-v6"}', encoding="utf-8"
    )
    (prod_dir / "engine.json").write_text(
        json.dumps(
            {
                "executable": str(bili_dest / "bilibili-upload-engine.exe"),
                "build_id": manifest["engine_build_id"],
                "capabilities_file": str(bili_dest / "capabilities.json"),
                "state_root": str(prod_bili_priv),
                "allow_self_only": True,
                "allow_hide_in_space": True,
            }
        ),
        encoding="utf-8",
    )
    (prod_dir / "baidu-engine.json").write_text(
        json.dumps(
            {
                "executable": str(
                    bundle
                    / "engines"
                    / manifest["baidu_engine_build_id"]
                    / "baidu-upload-engine.exe"
                ),
                "build_id": manifest["baidu_engine_build_id"],
                "capabilities_file": str(
                    bundle / "engines" / manifest["baidu_engine_build_id"] / "capabilities.json"
                ),
                "state_root": str(prod_baidu_priv),
            }
        ),
        encoding="utf-8",
    )

    # 2. 完整复制到独立演练目录（保留指向 prod_dir 的旧 engine.json / baidu-engine.json），随后破坏生产百度凭据防串读
    drill_dir = tmp_path / "v6_drill" / "upload-platform"
    shutil.copytree(prod_dir, drill_dir)
    (prod_baidu_priv / "credentials" / baidu_ref).unlink()
    prod_bili_bytes = (prod_bili_priv / "credentials" / bili_ref).read_bytes()

    local_appdata = tmp_path / "local"
    profile = "v6-drill-e2e"
    url = f"http://127.0.0.1:{_free_port()}"
    try:
        # 3. portable_control upgrade
        up = _run_control(
            bundle,
            "upgrade",
            drill_dir,
            local_appdata=local_appdata,
            profile=profile,
            api_url=url,
            expected=dep,
        )
        assert up["status"] == "upgraded" and up["deployment_id"] == dep
        assert inspect_database(drill_dir / "core" / "core.sqlite3")["status"] == "v8_current"

        # 确认 state_root 已刷新到演练目录且保留 allow_hide_in_space
        drill_bili_cfg = json.loads((drill_dir / "engine.json").read_text(encoding="utf-8"))
        drill_baidu_cfg = json.loads((drill_dir / "baidu-engine.json").read_text(encoding="utf-8"))
        assert (
            Path(drill_bili_cfg["state_root"]).resolve()
            == (drill_dir / "bilibili-private").resolve()
        )
        assert (
            Path(drill_baidu_cfg["state_root"]).resolve() == (drill_dir / "baidu-private").resolve()
        )
        assert drill_bili_cfg["allow_hide_in_space"] is True

        # 确认 v7 25 个自定义索引完整
        with closing(sqlite3.connect(drill_dir / "core" / "core.sqlite3")) as conn:
            custom_indexes = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
            assert len(custom_indexes) == 25

        # 4. portable_control start --no-worker 并核验账号与接口
        started = _run_control(
            bundle,
            "start",
            drill_dir,
            local_appdata=local_appdata,
            profile=profile,
            api_url=url,
            expected=dep,
            no_worker=True,
        )
        assert started["status"] == "started" and started["worker_enabled"] is False
        with httpx.Client(
            base_url=url + "/api/v1",
            headers={"X-Upload-Platform-Client": "cli-v1", "X-Upload-Platform-Deployment": dep},
            trust_env=False,
            timeout=10,
        ) as client:
            health = client.get("/system/health")
            assert health.status_code == 200 and health.json()["deployment_id"] == dep

            accounts_resp = client.get("/accounts")
            assert accounts_resp.status_code == 200
            accounts_body = accounts_resp.json()
            refs = {item["reference"]: item for item in accounts_body["items"]}
            assert refs["bilibili:290742778"]["credential_reference"] == bili_ref
            assert refs["baidu:1516492853"]["credential_reference"] == baidu_ref
            assert "state_root" not in accounts_resp.text

            overview = client.get("/system/overview")
            assert overview.status_code == 200
            platforms_resp = client.get("/platforms")
            assert platforms_resp.status_code == 200
            platforms_map = {item["id"]: item for item in platforms_resp.json()["items"]}
            assert platforms_map["bilibili"]["enabled"] is True
            assert platforms_map["baidu"]["enabled"] is True
            assert "items" in client.get("/tasks").json()
            assert "items" in client.get("/batches").json()

        # 5. portable_control stop
        stopped = _run_control(
            bundle,
            "stop",
            drill_dir,
            local_appdata=local_appdata,
            profile=profile,
            api_url=url,
            expected=dep,
        )
        assert stopped["status"] == "stopped"

        # 6. portable_control rollback：演练目录回退至 v6，生产目录零改动
        rolled = _run_control(
            bundle,
            "rollback",
            drill_dir,
            local_appdata=local_appdata,
            profile=profile,
            api_url=url,
            expected=dep,
        )
        assert rolled["status"] == "rolled_back" and rolled["deployment_id"] == dep
        assert inspect_database(drill_dir / "core" / "core.sqlite3")["status"] == "v6_upgradeable"
        assert (drill_dir / "baidu-private" / "credentials" / baidu_ref).is_file()
        assert (drill_dir / "bilibili-private" / "credentials" / bili_ref).is_file()
        assert not (prod_baidu_priv / "credentials" / baidu_ref).exists()
        assert (prod_bili_priv / "credentials" / bili_ref).read_bytes() == prod_bili_bytes
    finally:
        _cleanup_isolated_profiles(local_appdata)
