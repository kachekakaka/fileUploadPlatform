"""第 2 批（DESIGN-B2-CONTRACT-VERIFY）集成测试：assets_verified、preview_id 复用、网盘草稿单遍扫描与响应瘦身。"""

from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import insert
import yaml

from upload_platform.adapters.baidu.config import BaiduEngineConfig
from upload_platform.adapters.bilibili.config import EngineConfig
from upload_platform.api.app import create_app
from upload_platform.application import submissions
from upload_platform.application.service import Service
from upload_platform.domain.core import Problem, canonical, uid
from upload_platform.execution.leases import ExecutionStore
from upload_platform.execution.runtime import Supervisor
from upload_platform.infrastructure import database as db, files as files_mod


def _make_bilibili_config(tmp_path: Path, build_id: str = "bili-b2-test") -> EngineConfig:
    caps = tmp_path / "bili_caps.json"
    caps.write_text(
        json.dumps(
            {
                "protocol_version": 1,
                "engine_build_id": build_id,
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
    return EngineConfig(Path(sys.executable), build_id, tmp_path / "bili-state", caps)


def _make_baidu_config(tmp_path: Path, build_id: str = "bdu-b2-test") -> BaiduEngineConfig:
    caps = tmp_path / "baidu_caps.json"
    caps.write_text(
        json.dumps(
            {
                "protocol_version": 1,
                "engine_build_id": build_id,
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
    return BaiduEngineConfig(Path(sys.executable), build_id, tmp_path / "bdu-state", caps, True, ())


def _write_yaml(path: Path, data: dict) -> str:
    raw = yaml.safe_dump(data, allow_unicode=True, sort_keys=False).encode("utf-8")
    path.write_bytes(raw)
    return submissions.version(raw)


def _track_asset_io(monkeypatch):
    counts = {"asset_opens": 0, "dir_checks": 0}
    orig_open_at = files_mod._open_asset_at
    orig_dir_at = files_mod.directory_info_at
    from upload_platform.application import manifest as manifest_mod

    def wrapped_open(*args, **kwargs):
        counts["asset_opens"] += 1
        return orig_open_at(*args, **kwargs)

    def wrapped_dir(*args, **kwargs):
        counts["dir_checks"] += 1
        return orig_dir_at(*args, **kwargs)

    monkeypatch.setattr(files_mod, "_open_asset_at", wrapped_open)
    monkeypatch.setattr(files_mod, "directory_info_at", wrapped_dir)
    monkeypatch.setattr(manifest_mod, "directory_info_at", wrapped_dir)
    return counts


def _make_junction(link_path: Path, target_path: Path) -> None:
    subprocess.run(
        [
            "pwsh",
            "-NoProfile",
            "-Command",
            "New-Item -ItemType Junction -Path $env:LINK_PATH -Target $env:LINK_TARGET",
        ],
        env={**os.environ, "LINK_PATH": str(link_path), "LINK_TARGET": str(target_path)},
        check=True,
        capture_output=True,
    )


def test_assets_verified_default_false_and_true_for_preview_and_automatic_submit(
    config, tmp_path, monkeypatch
):
    cfg = replace(config, baidu=_make_baidu_config(tmp_path))
    app = create_app(cfg)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        with app.state.database.transaction() as conn:
            conn.execute(
                insert(db.accounts).values(
                    [
                        dict(
                            id=uid(),
                            platform="fake",
                            reference="acc-fake-on",
                            display_name="FakeOn",
                            concurrency_limit=1,
                            remote_user_id=None,
                            credential_reference=None,
                            enabled=True,
                        ),
                        dict(
                            id=uid(),
                            platform="fake",
                            reference="acc-fake-off",
                            display_name="FakeOff",
                            concurrency_limit=1,
                            remote_user_id=None,
                            credential_reference=None,
                            enabled=False,
                        ),
                        dict(
                            id=uid(),
                            platform="baidu",
                            reference="acc-bdu-on",
                            display_name="BaiduOn",
                            concurrency_limit=1,
                            remote_user_id="667788",
                            credential_reference="cred-bdu",
                            enabled=True,
                        ),
                    ]
                )
            )

        work_dir = tmp_path / "work_verified"
        work_dir.mkdir()
        # 故意不创建 v0..v4 文件：默认 assets_verified=False 必须拒绝，True 则跳过逐文件打开
        manifest = {
            "version": 1,
            "work": {"id": uid(), "ready": True, "title": "已验素材测试"},
            "assets": {"videos": [{"id": f"v{i}", "path": f"clip_{i}.mp4"} for i in range(5)]},
            "upload_units": [
                {
                    "id": "u1",
                    "mode": "multipart",
                    "videos": [f"v{i}" for i in range(5)],
                    "targets": [{"platform": "fake", "account": "acc-fake-on", "enabled": True}],
                }
            ],
        }
        yaml_path = work_dir / "upload.yaml"
        ver = _write_yaml(yaml_path, manifest)

        # 1. 默认行为（未传 assets_verified -> False）：公开预览和自动提交都会校验文件并报错
        resp_def_preview = client.post(
            "/api/v1/submissions/preview",
            json={"manifest_path": str(yaml_path), "asset_root": str(work_dir)},
        )
        assert resp_def_preview.status_code == 422
        assert resp_def_preview.json()["code"] == "invalid_path"

        resp_def_submit = client.post(
            "/api/v1/submissions",
            headers={"Idempotency-Key": uid()},
            json={
                "manifest_path": str(yaml_path),
                "asset_root": str(work_dir),
                "expected_version": ver,
            },
        )
        assert resp_def_submit.status_code == 422
        assert resp_def_submit.json()["code"] == "invalid_path"

        # 2. assets_verified=True：预览与自动提交只打开 upload.yaml（1 次），不打开 5 个视频文件
        io_counts = _track_asset_io(monkeypatch)
        resp_preview = client.post(
            "/api/v1/submissions/preview",
            json={
                "manifest_path": str(yaml_path),
                "asset_root": str(work_dir),
                "assets_verified": True,
            },
        )
        assert resp_preview.status_code == 200, resp_preview.text
        assert io_counts["asset_opens"] == 1
        assert io_counts["dir_checks"] == 0

        io_counts["asset_opens"] = 0
        resp_submit = client.post(
            "/api/v1/submissions",
            headers={"Idempotency-Key": uid()},
            json={
                "manifest_path": str(yaml_path),
                "asset_root": str(work_dir),
                "expected_version": ver,
                "assets_verified": True,
            },
        )
        assert resp_submit.status_code == 201, resp_submit.text
        assert io_counts["asset_opens"] == 1
        assert len(resp_submit.json()["task_ids"]) == 1

        # 3. 即使 assets_verified=True，版本冲突、路径穿越、停用账号、重复源文件、根目录联接仍全部拦截
        bad_ver = client.post(
            "/api/v1/submissions",
            headers={"Idempotency-Key": uid()},
            json={
                "manifest_path": str(yaml_path),
                "asset_root": str(work_dir),
                "expected_version": "0" * 64,
                "assets_verified": True,
            },
        )
        assert bad_ver.status_code == 409
        assert bad_ver.json()["code"] == "version_conflict"

        traversal_dir = tmp_path / "work_traversal"
        traversal_dir.mkdir()
        traversal_yaml = traversal_dir / "upload.yaml"
        traversal_ver = _write_yaml(
            traversal_yaml,
            {
                "version": 1,
                "work": {"id": uid(), "ready": True, "title": "越界测试"},
                "assets": {"videos": [{"id": "v1", "path": "../escape.mp4"}]},
                "upload_units": [
                    {
                        "id": "u1",
                        "mode": "independent",
                        "videos": ["v1"],
                        "targets": [
                            {"platform": "fake", "account": "acc-fake-on", "enabled": True}
                        ],
                    }
                ],
            },
        )
        bad_rel = client.post(
            "/api/v1/submissions",
            headers={"Idempotency-Key": uid()},
            json={
                "manifest_path": str(traversal_yaml),
                "asset_root": str(traversal_dir),
                "expected_version": traversal_ver,
                "assets_verified": True,
            },
        )
        assert bad_rel.status_code == 422
        assert bad_rel.json()["code"] == "invalid_path"

        disabled_dir = tmp_path / "work_disabled"
        disabled_dir.mkdir()
        disabled_yaml = disabled_dir / "upload.yaml"
        disabled_ver = _write_yaml(
            disabled_yaml,
            {
                "version": 1,
                "work": {"id": uid(), "ready": True, "title": "停用账号测试"},
                "assets": {"videos": [{"id": "v1", "path": "a.mp4"}]},
                "upload_units": [
                    {
                        "id": "u1",
                        "mode": "independent",
                        "videos": ["v1"],
                        "targets": [
                            {"platform": "fake", "account": "acc-fake-off", "enabled": True}
                        ],
                    }
                ],
            },
        )
        bad_acc = client.post(
            "/api/v1/submissions",
            headers={"Idempotency-Key": uid()},
            json={
                "manifest_path": str(disabled_yaml),
                "asset_root": str(disabled_dir),
                "expected_version": disabled_ver,
                "assets_verified": True,
            },
        )
        assert bad_acc.status_code == 409
        assert bad_acc.json()["code"] == "invalid_account"

        # file_set：根目录被换成目录联接时即使 assets_verified=True 也必须拦截
        real_root = tmp_path / "fs_real"
        real_root.mkdir()
        junc_root = tmp_path / "fs_junc"
        _make_junction(junc_root, real_root)
        meta_dir = tmp_path / "fs_meta"
        meta_dir.mkdir()
        fs_yaml = meta_dir / "upload.yaml"
        fs_ver = _write_yaml(
            fs_yaml,
            {
                "version": 2,
                "work": {"id": uid(), "ready": True, "title": "联接根测试"},
                "assets": {"files": [{"id": "f1", "path": "a.bin"}]},
                "upload_units": [
                    {
                        "id": "u1",
                        "mode": "file_set",
                        "directories": [],
                        "files": [{"asset": "f1", "relative_path": "a.bin"}],
                        "targets": [
                            {
                                "platform": "baidu",
                                "account": "acc-bdu-on",
                                "enabled": True,
                                "options": {"remote_directory": "/", "conflict_policy": "fail"},
                            }
                        ],
                    }
                ],
            },
        )
        bad_junc = client.post(
            "/api/v1/submissions",
            headers={"Idempotency-Key": uid()},
            json={
                "manifest_path": str(fs_yaml),
                "asset_root": str(junc_root),
                "expected_version": fs_ver,
                "assets_verified": True,
            },
        )
        assert bad_junc.status_code == 422
        assert bad_junc.json()["code"] == "unsupported_reparse_point"


def test_worker_rejects_missing_or_escaped_asset_accepted_with_assets_verified(config, tmp_path):
    cfg = replace(config, baidu=_make_baidu_config(tmp_path))
    app = create_app(cfg)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        with app.state.database.transaction() as conn:
            conn.execute(
                insert(db.accounts).values(
                    [
                        dict(
                            id=uid(),
                            platform="fake",
                            reference="acc-fake-w",
                            display_name="FakeW",
                            concurrency_limit=1,
                            remote_user_id=None,
                            credential_reference=None,
                            enabled=True,
                        ),
                        dict(
                            id=uid(),
                            platform="baidu",
                            reference="acc-bdu-w",
                            display_name="BaiduW",
                            concurrency_limit=1,
                            remote_user_id="991122",
                            credential_reference="cred-w",
                            enabled=True,
                        ),
                    ]
                )
            )

        # Fake 任务：受理期因 assets_verified=True 通过，但原件缺失 -> Worker 执行前拦截为 FAILED
        fake_dir = tmp_path / "fake_missing"
        fake_dir.mkdir()
        fake_yaml = fake_dir / "upload.yaml"
        fake_ver = _write_yaml(
            fake_yaml,
            {
                "version": 1,
                "work": {"id": uid(), "ready": True, "title": "缺失原件保底"},
                "assets": {"videos": [{"id": "v1", "path": "missing.mp4"}]},
                "upload_units": [
                    {
                        "id": "u1",
                        "mode": "independent",
                        "videos": ["v1"],
                        "targets": [{"platform": "fake", "account": "acc-fake-w", "enabled": True}],
                    }
                ],
            },
        )
        resp_fake = client.post(
            "/api/v1/submissions",
            headers={"Idempotency-Key": uid()},
            json={
                "manifest_path": str(fake_yaml),
                "asset_root": str(fake_dir),
                "expected_version": fake_ver,
                "assets_verified": True,
            },
        )
        assert resp_fake.status_code == 201
        fake_task_id = resp_fake.json()["task_ids"][0]

        # Baidu 任务：受理期因 assets_verified=True 通过，但子目录被替换为目录联接 -> Worker 执行前拦截为 FAILED
        bdu_dir = tmp_path / "bdu_junc_child"
        bdu_dir.mkdir()
        outside = tmp_path / "outside_secret"
        outside.mkdir()
        (outside / "secret.bin").write_bytes(b"secret")
        _make_junction(bdu_dir / "sub", outside)
        bdu_yaml = bdu_dir / "upload.yaml"
        bdu_ver = _write_yaml(
            bdu_yaml,
            {
                "version": 2,
                "work": {"id": uid(), "ready": True, "title": "子联接保底"},
                "assets": {"files": [{"id": "f1", "path": "sub/secret.bin"}]},
                "upload_units": [
                    {
                        "id": "u1",
                        "mode": "file_set",
                        "directories": [{"id": "d1", "relative_path": "sub"}],
                        "files": [{"asset": "f1", "relative_path": "sub/secret.bin"}],
                        "targets": [
                            {
                                "platform": "baidu",
                                "account": "acc-bdu-w",
                                "enabled": True,
                                "options": {"remote_directory": "/", "conflict_policy": "fail"},
                            }
                        ],
                    }
                ],
            },
        )
        resp_bdu = client.post(
            "/api/v1/submissions",
            headers={"Idempotency-Key": uid()},
            json={
                "manifest_path": str(bdu_yaml),
                "asset_root": str(bdu_dir),
                "expected_version": bdu_ver,
                "assets_verified": True,
            },
        )
        assert resp_bdu.status_code == 201
        bdu_task_id = resp_bdu.json()["task_ids"][0]

        # 把父目录标为 SUCCEEDED 并让子任务进入 QUEUED，模拟 Worker 真正执行该百度文件任务
        with app.state.database.transaction() as conn:
            from sqlalchemy import update

            conn.execute(
                update(db.tasks)
                .where(db.tasks.c.id == bdu_task_id)
                .values(status="QUEUED", parent_directory_operation_id=None)
            )

        store = ExecutionStore(app.state.database)
        store.register()
        supervisor = Supervisor(store)
        service = Service(app.state.database)

        for _ in range(2):
            attempt = store.claim()
            assert attempt is not None
            supervisor.execute(attempt)

        fake_task = service.task(fake_task_id)
        assert fake_task["status"] == "FAILED"
        fake_attempts = client.get(f"/api/v1/tasks/{fake_task_id}/attempts").json()["items"]
        assert fake_attempts and fake_attempts[-1]["error"] == "asset_unavailable"
        assert fake_attempts[-1]["execution"].get("pid") is None

        bdu_task = service.task(bdu_task_id)
        assert bdu_task["status"] == "FAILED"
        bdu_attempts = client.get(f"/api/v1/tasks/{bdu_task_id}/attempts").json()["items"]
        assert bdu_attempts and bdu_attempts[-1]["error"] == "unsupported_reparse_point"
        assert bdu_attempts[-1]["execution"].get("pid") is None


def test_bilibili_worker_and_preview_id_missing_file_rejected_before_engine_launch(
    config, tmp_path
):
    cfg = replace(config, bilibili=_make_bilibili_config(tmp_path))
    app = create_app(cfg)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        with app.state.database.transaction() as conn:
            conn.execute(
                insert(db.accounts).values(
                    [
                        dict(
                            id=uid(),
                            platform="bilibili",
                            reference="acc-bili-w",
                            display_name="BiliW",
                            concurrency_limit=1,
                            remote_user_id="123456",
                            credential_reference="bili-cred-w",
                            enabled=True,
                        ),
                        dict(
                            id=uid(),
                            platform="fake",
                            reference="acc-fake-p",
                            display_name="FakeP",
                            concurrency_limit=1,
                            remote_user_id=None,
                            credential_reference=None,
                            enabled=True,
                        ),
                    ]
                )
            )

        # 1. B 站任务经 assets_verified=True 受理，原件缺失 -> Worker 执行前拦截（invalid_path，不启动引擎）
        bili_dir = tmp_path / "bili_missing"
        bili_dir.mkdir()
        bili_yaml = bili_dir / "upload.yaml"
        bili_ver = _write_yaml(
            bili_yaml,
            {
                "version": 1,
                "work": {
                    "id": uid(),
                    "ready": True,
                    "title": "B站缺失原件",
                    "description": "desc",
                    "tags": ["tag1"],
                },
                "assets": {"videos": [{"id": "v1", "path": "gone.mp4"}]},
                "upload_units": [
                    {
                        "id": "u1",
                        "mode": "independent",
                        "videos": ["v1"],
                        "targets": [
                            {
                                "platform": "bilibili",
                                "account": "acc-bili-w",
                                "enabled": True,
                                "options": {
                                    "publish_mode": "public",
                                    "category_id": 17,
                                    "copyright": 1,
                                },
                            }
                        ],
                    }
                ],
            },
        )
        r_bili = client.post(
            "/api/v1/submissions",
            headers={"Idempotency-Key": uid()},
            json={
                "manifest_path": str(bili_yaml),
                "asset_root": str(bili_dir),
                "expected_version": bili_ver,
                "assets_verified": True,
            },
        )
        assert r_bili.status_code == 201, r_bili.text
        bili_task_id = r_bili.json()["task_ids"][0]

        # 2. preview_id 复用受理后原件被删除 -> Worker 执行前拦截（asset_unavailable，不启动引擎）
        prev_dir = tmp_path / "prev_vanish"
        prev_dir.mkdir()
        vid_file = prev_dir / "v1.mp4"
        vid_file.write_bytes(b"video")
        prev_yaml = prev_dir / "upload.yaml"
        _write_yaml(
            prev_yaml,
            {
                "version": 1,
                "work": {"id": uid(), "ready": True, "title": "预览后消失"},
                "assets": {"videos": [{"id": "v1", "path": "v1.mp4"}]},
                "upload_units": [
                    {
                        "id": "u1",
                        "mode": "independent",
                        "videos": ["v1"],
                        "targets": [{"platform": "fake", "account": "acc-fake-p", "enabled": True}],
                    }
                ],
            },
        )
        r_prev = client.post(
            "/api/v1/submissions/preview",
            json={"manifest_path": str(prev_yaml), "asset_root": str(prev_dir)},
        )
        assert r_prev.status_code == 200
        vid_file.unlink()
        r_sub = client.post(
            "/api/v1/submissions",
            headers={"Idempotency-Key": uid()},
            json={"preview_id": r_prev.json()["preview_id"]},
        )
        assert r_sub.status_code == 201
        prev_task_id = r_sub.json()["task_ids"][0]

        store = ExecutionStore(app.state.database)
        store.register()
        supervisor = Supervisor(store)
        service = Service(app.state.database)

        for _ in range(2):
            attempt = store.claim()
            assert attempt is not None
            supervisor.execute(attempt)

        bili_task = service.task(bili_task_id)
        assert bili_task["status"] == "FAILED"
        bili_attempts = client.get(f"/api/v1/tasks/{bili_task_id}/attempts").json()["items"]
        assert bili_attempts and bili_attempts[-1]["error"] == "invalid_path"
        assert bili_attempts[-1]["execution"].get("pid") is None

        prev_task = service.task(prev_task_id)
        assert prev_task["status"] == "FAILED"
        prev_attempts = client.get(f"/api/v1/tasks/{prev_task_id}/attempts").json()["items"]
        assert prev_attempts and prev_attempts[-1]["error"] == "asset_unavailable"
        assert prev_attempts[-1]["execution"].get("pid") is None


def test_stream_preview_assets_verified_idempotency_compat_and_extra_guards(config, tmp_path):
    cfg = replace(
        config, bilibili=_make_bilibili_config(tmp_path), baidu=_make_baidu_config(tmp_path)
    )
    app = create_app(cfg)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        with app.state.database.transaction() as conn:
            conn.execute(
                insert(db.accounts).values(
                    [
                        dict(
                            id=uid(),
                            platform="bilibili",
                            reference="acc-bili-g",
                            display_name="BiliG",
                            concurrency_limit=1,
                            remote_user_id="654321",
                            credential_reference="bili-cred-g",
                            enabled=True,
                        ),
                        dict(
                            id=uid(),
                            platform="baidu",
                            reference="acc-bdu-g",
                            display_name="BaiduG",
                            concurrency_limit=1,
                            remote_user_id="887766",
                            credential_reference="bdu-cred-g",
                            enabled=True,
                        ),
                    ]
                )
            )

        # 1. progress=1 流式公开预览传 assets_verified=True 必须正常返回 NDJSON result，不得抛 UnboundLocalError
        stream_dir = tmp_path / "stream_verified"
        stream_dir.mkdir()
        stream_yaml = stream_dir / "upload.yaml"
        stream_ver = _write_yaml(
            stream_yaml,
            {
                "version": 1,
                "work": {
                    "id": uid(),
                    "ready": True,
                    "title": "流式已验预览",
                    "description": "d",
                    "tags": ["t"],
                },
                "assets": {"videos": [{"id": "v1", "path": "not_on_disk.mp4"}]},
                "upload_units": [
                    {
                        "id": "u1",
                        "mode": "independent",
                        "videos": ["v1"],
                        "targets": [
                            {
                                "platform": "bilibili",
                                "account": "acc-bili-g",
                                "enabled": True,
                                "options": {
                                    "publish_mode": "public",
                                    "category_id": 17,
                                    "copyright": 1,
                                },
                            }
                        ],
                    }
                ],
            },
        )
        r_stream = client.post(
            "/api/v1/submissions/preview?progress=1",
            json={
                "manifest_path": str(stream_yaml),
                "asset_root": str(stream_dir),
                "assets_verified": True,
            },
        )
        assert r_stream.status_code == 200
        lines = [json.loads(line) for line in r_stream.text.splitlines() if line.strip()]
        assert lines[-1]["type"] == "result"
        assert lines[-1]["data"]["config_version"] == stream_ver

        # 2. 升级前落库的不含 assets_verified 的自动提交幂等键，升级后原样重放必须返回原回执而非 409 冲突
        legacy_key = uid()
        legacy_receipt = {
            "work_id": uid(),
            "task_ids": [uid()],
            "status": "accepted",
            "config_version": stream_ver,
        }
        legacy_req = {
            "manifest_path": files_mod.lexical_root(str(stream_yaml)),
            "asset_root": files_mod.lexical_root(str(stream_dir)),
            "expected_version": stream_ver,
            "execution": {"type": "immediate"},
            "source": None,
        }
        with app.state.database.transaction() as conn:
            conn.execute(
                insert(db.idempotency).values(
                    id=uid(),
                    scope=submissions.SCOPE,
                    key=legacy_key,
                    request=canonical(legacy_req),
                    http_status=201,
                    response=legacy_receipt,
                )
            )
        r_replay = client.post(
            "/api/v1/submissions",
            headers={"Idempotency-Key": legacy_key},
            json={
                "manifest_path": str(stream_yaml),
                "asset_root": str(stream_dir),
                "expected_version": stream_ver,
            },
        )
        assert r_replay.status_code == 201, r_replay.text
        assert r_replay.json() == legacy_receipt

        # 3. assets_verified=True 下：引擎能力不符（B 站 self_only 未支持）仍报 409 UNSUPPORTED_OPTION
        cap_dir = tmp_path / "cap_mismatch"
        cap_dir.mkdir()
        cap_yaml = cap_dir / "upload.yaml"
        cap_ver = _write_yaml(
            cap_yaml,
            {
                "version": 1,
                "work": {
                    "id": uid(),
                    "ready": True,
                    "title": "能力不符",
                    "description": "d",
                    "tags": ["t"],
                },
                "assets": {"videos": [{"id": "v1", "path": "missing.mp4"}]},
                "upload_units": [
                    {
                        "id": "u1",
                        "mode": "independent",
                        "videos": ["v1"],
                        "targets": [
                            {
                                "platform": "bilibili",
                                "account": "acc-bili-g",
                                "enabled": True,
                                "options": {
                                    "publish_mode": "self_only",
                                    "category_id": 17,
                                    "copyright": 1,
                                },
                            }
                        ],
                    }
                ],
            },
        )
        r_cap = client.post(
            "/api/v1/submissions",
            headers={"Idempotency-Key": uid()},
            json={
                "manifest_path": str(cap_yaml),
                "asset_root": str(cap_dir),
                "expected_version": cap_ver,
                "assets_verified": True,
            },
        )
        assert r_cap.status_code == 409
        assert r_cap.json()["code"] == "UNSUPPORTED_OPTION"

        # 4. assets_verified=True 下：file_set 重复源文件仍报 422 duplicate_source_file
        dup_dir = tmp_path / "dup_src"
        dup_dir.mkdir()
        dup_yaml = dup_dir / "upload.yaml"
        dup_ver = _write_yaml(
            dup_yaml,
            {
                "version": 2,
                "work": {"id": uid(), "ready": True, "title": "重复源文件"},
                "assets": {"files": [{"id": "f1", "path": "a.bin"}, {"id": "f2", "path": "a.bin"}]},
                "upload_units": [
                    {
                        "id": "u1",
                        "mode": "file_set",
                        "directories": [],
                        "files": [
                            {"asset": "f1", "relative_path": "x.bin"},
                            {"asset": "f2", "relative_path": "y.bin"},
                        ],
                        "targets": [
                            {
                                "platform": "baidu",
                                "account": "acc-bdu-g",
                                "enabled": True,
                                "options": {"remote_directory": "/", "conflict_policy": "fail"},
                            }
                        ],
                    }
                ],
            },
        )
        r_dup = client.post(
            "/api/v1/submissions",
            headers={"Idempotency-Key": uid()},
            json={
                "manifest_path": str(dup_yaml),
                "asset_root": str(dup_dir),
                "expected_version": dup_ver,
                "assets_verified": True,
            },
        )
        assert r_dup.status_code == 422
        assert r_dup.json()["code"] == "duplicate_source_file"

        # 5. assets_verified=True 下：跨批次引用在途成员仍报 409 台账冲突
        wid = uid()
        batch_dir = tmp_path / "ledger_conflict"
        batch_dir.mkdir()
        b_yaml = batch_dir / "upload.yaml"
        v1 = _write_yaml(
            b_yaml,
            {
                "version": 2,
                "work": {"id": wid, "ready": True, "title": "批次一"},
                "assets": {"files": [{"id": "f1", "path": "a.bin"}]},
                "upload_units": [
                    {
                        "id": "u1",
                        "mode": "file_set",
                        "directories": [],
                        "files": [{"asset": "f1", "relative_path": "a.bin"}],
                        "targets": [
                            {
                                "platform": "baidu",
                                "account": "acc-bdu-g",
                                "enabled": True,
                                "options": {"remote_directory": "/", "conflict_policy": "fail"},
                            }
                        ],
                    }
                ],
            },
        )
        r_first = client.post(
            "/api/v1/submissions",
            headers={"Idempotency-Key": uid()},
            json={
                "manifest_path": str(b_yaml),
                "asset_root": str(batch_dir),
                "expected_version": v1,
                "assets_verified": True,
            },
        )
        assert r_first.status_code == 201
        v2 = _write_yaml(
            b_yaml,
            {
                "version": 2,
                "work": {"id": wid, "ready": True, "title": "批次二"},
                "assets": {"files": [{"id": "f1", "path": "a.bin"}, {"id": "f2", "path": "b.bin"}]},
                "upload_units": [
                    {
                        "id": "u1",
                        "mode": "file_set",
                        "directories": [],
                        "files": [
                            {"asset": "f1", "relative_path": "a.bin"},
                            {"asset": "f2", "relative_path": "b.bin"},
                        ],
                        "targets": [
                            {
                                "platform": "baidu",
                                "account": "acc-bdu-g",
                                "enabled": True,
                                "options": {"remote_directory": "/", "conflict_policy": "fail"},
                            }
                        ],
                    }
                ],
            },
        )
        r_conflict = client.post(
            "/api/v1/submissions",
            headers={"Idempotency-Key": uid()},
            json={
                "manifest_path": str(b_yaml),
                "asset_root": str(batch_dir),
                "expected_version": v2,
                "assets_verified": True,
            },
        )
        assert r_conflict.status_code == 409
        assert r_conflict.json()["code"] == "batch_reuse_inflight_blocked"


def test_manual_submit_reuses_valid_preview_and_still_rejects_yaml_or_root_tamper(
    config, tmp_path, clock, monkeypatch
):
    from upload_platform.application import drafts

    cfg = replace(config, baidu=_make_baidu_config(tmp_path))
    database = db.Database(cfg)
    database.initialize()
    try:
        acc_id = uid()
        with database.transaction() as conn:
            conn.execute(
                insert(db.accounts).values(
                    id=acc_id,
                    platform="baidu",
                    reference="acc-bdu-prev",
                    display_name="BaiduPrev",
                    concurrency_limit=1,
                    remote_user_id="778899",
                    credential_reference="cred-prev",
                    enabled=True,
                )
            )
        service = Service(database, clock)
        unified = submissions.UnifiedSubmissions(service)
        manual_drafts = drafts.BaiduUploadDrafts(service, unified)

        folder = tmp_path / "preview_reuse_folder"
        for d in range(4):
            sub = folder / f"d{d}"
            sub.mkdir(parents=True)
            for f in range(5):
                (sub / f"f{f}.bin").write_bytes(b"12345")

        preview = manual_drafts.build_and_preview(
            drafts.DraftBuildRequest(
                account_id=acc_id,
                remote_directory="/复用测试",
                paths=[str(folder)],
            )
        )

        # 1. 有效 preview_id 提交：只读 1 次 upload.yaml 核对 config_version，不再逐个打开 20 个文件或 5 个目录
        io_counts = _track_asset_io(monkeypatch)
        status, receipt = unified.submit(
            uid(), submissions.ManualSubmission(preview_id=preview.preview_id)
        )
        assert status == 201
        assert len(receipt["task_ids"]) == 20
        assert io_counts["asset_opens"] == 1
        assert io_counts["dir_checks"] == 0

        # 2. YAML 内容被篡改 -> 立即报 409 version_conflict
        folder2 = tmp_path / "tamper_yaml"
        folder2.mkdir()
        (folder2 / "a.txt").write_bytes(b"ok")
        preview2 = manual_drafts.build_and_preview(
            drafts.DraftBuildRequest(
                account_id=acc_id, remote_directory="/篡改", paths=[str(folder2)]
            )
        )
        draft_yaml = cfg.data_dir / "drafts" / preview2.draft_id / "upload.yaml"
        draft_yaml.write_text(
            draft_yaml.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8"
        )
        with pytest.raises(Problem) as exc_ver:
            unified.submit(uid(), submissions.ManualSubmission(preview_id=preview2.preview_id))
        assert exc_ver.value.code == "version_conflict"

        # 3. file_set asset_root 被替换为目录联接 -> 仍立即拒绝 unsupported_reparse_point
        folder3 = tmp_path / "tamper_root"
        other3 = tmp_path / "other_root"
        folder3.mkdir()
        other3.mkdir()
        (folder3 / "a.txt").write_bytes(b"a")
        (other3 / "a.txt").write_bytes(b"b")
        preview3 = manual_drafts.build_and_preview(
            drafts.DraftBuildRequest(
                account_id=acc_id,
                remote_directory="/联接根",
                paths=[str(folder3)],
                keep_top_directory=False,
            )
        )
        folder3.rename(tmp_path / "tamper_root_orig")
        _make_junction(folder3, other3)
        with pytest.raises(Problem) as exc_junc:
            unified.submit(uid(), submissions.ManualSubmission(preview_id=preview3.preview_id))
        assert exc_junc.value.code == "unsupported_reparse_point"

        # 3b. 非 file_set（Fake）的 asset_root 被替换为指向他处的目录联接 -> 也拦截为 invalid_path
        with database.transaction() as conn:
            conn.execute(
                insert(db.accounts).values(
                    id=uid(),
                    platform="fake",
                    reference="acc-fake-root",
                    display_name="FakeRoot",
                    concurrency_limit=1,
                    enabled=True,
                )
            )
        non_fs_root = tmp_path / "non_fs_root"
        non_fs_other = tmp_path / "non_fs_other"
        non_fs_meta = tmp_path / "non_fs_meta"
        for d in (non_fs_root, non_fs_other, non_fs_meta):
            d.mkdir()
        (non_fs_root / "v.mp4").write_bytes(b"v")
        (non_fs_other / "v.mp4").write_bytes(b"evil")
        non_fs_yaml = non_fs_meta / "upload.yaml"
        _write_yaml(
            non_fs_yaml,
            {
                "version": 1,
                "work": {"id": uid(), "ready": True, "title": "非文件集根替换"},
                "assets": {"videos": [{"id": "v1", "path": "v.mp4"}]},
                "upload_units": [
                    {
                        "id": "u1",
                        "mode": "independent",
                        "videos": ["v1"],
                        "targets": [
                            {"platform": "fake", "account": "acc-fake-root", "enabled": True}
                        ],
                    }
                ],
            },
        )
        non_fs_preview = unified.preview(
            submissions.SubmissionPaths(manifest_path=str(non_fs_yaml), asset_root=str(non_fs_root))
        )
        non_fs_root.rename(tmp_path / "non_fs_root_orig")
        _make_junction(non_fs_root, non_fs_other)
        with pytest.raises(Problem) as exc_non_fs:
            unified.submit(
                uid(), submissions.ManualSubmission(preview_id=non_fs_preview["preview_id"])
            )
        assert exc_non_fs.value.code == "invalid_path"

        # 4. 超过预览 TTL -> 报 409 preview_expired
        folder4 = tmp_path / "expire_root"
        folder4.mkdir()
        (folder4 / "x.txt").write_bytes(b"x")
        preview4 = manual_drafts.build_and_preview(
            drafts.DraftBuildRequest(
                account_id=acc_id, remote_directory="/过期", paths=[str(folder4)]
            )
        )
        clock.value += submissions.PREVIEW_TTL + 1
        with pytest.raises(Problem) as exc_exp:
            unified.submit(uid(), submissions.ManualSubmission(preview_id=preview4.preview_id))
        assert exc_exp.value.code == "preview_expired"
    finally:
        database.close()


def test_baidu_draft_single_pass_scan_preserves_size_warnings_and_reparse_rejection(
    config, tmp_path, clock, monkeypatch
):
    from upload_platform.application import drafts

    cfg = replace(config, baidu=_make_baidu_config(tmp_path))
    database = db.Database(cfg)
    database.initialize()
    try:
        acc_id = uid()
        with database.transaction() as conn:
            conn.execute(
                insert(db.accounts).values(
                    id=acc_id,
                    platform="baidu",
                    reference="acc-bdu-scan",
                    display_name="BaiduScan",
                    concurrency_limit=1,
                    remote_user_id="334455",
                    credential_reference="cred-scan",
                    enabled=True,
                )
            )
        service = Service(database, clock)
        unified = submissions.UnifiedSubmissions(service)
        manual_drafts = drafts.BaiduUploadDrafts(service, unified)

        folder = tmp_path / "single_pass_dir"
        (folder / "empty_sub").mkdir(parents=True)
        (folder / "nested" / "deep").mkdir(parents=True)
        (folder / "zero.bin").write_bytes(b"")
        for i in range(15):
            (folder / "nested" / "deep" / f"f{i:02d}.bin").write_bytes(b"hello")

        io_counts = _track_asset_io(monkeypatch)
        preview = manual_drafts.build_and_preview(
            drafts.DraftBuildRequest(
                account_id=acc_id,
                remote_directory="/单遍测试",
                paths=[str(folder)],
            )
        )
        # 16 个文件各打开校验 1 次 + 1 次读回草稿 upload.yaml = 17 次；不再由 directory_info_at 复查全部目录
        assert io_counts["asset_opens"] == 17
        assert io_counts["dir_checks"] == 0
        assert preview.summary.file_count == 16
        assert preview.summary.zero_byte_count == 1
        assert preview.summary.empty_directory_count == 1
        assert preview.summary.total_bytes == 15 * 5
        assert any("空目录" in w for w in preview.warnings)
        assert any("0 字节" in w for w in preview.warnings)

        # 子目录中含目录联接仍必须拒绝
        bad_folder = tmp_path / "single_pass_bad"
        bad_folder.mkdir()
        ext = tmp_path / "ext_target"
        ext.mkdir()
        (ext / "a.txt").write_bytes(b"a")
        _make_junction(bad_folder / "link_sub", ext)
        with pytest.raises(Problem) as exc_bad_sub:
            manual_drafts.build_and_preview(
                drafts.DraftBuildRequest(
                    account_id=acc_id,
                    remote_directory="/单遍联接",
                    paths=[str(bad_folder)],
                )
            )
        assert exc_bad_sub.value.code == "unsupported_reparse_point"

        # 直选多个散文件：在开句柄校验阶段同样报告 files 进度，支持流式预览进度推进与取消中断
        multi_dir = tmp_path / "multi_direct_files"
        multi_dir.mkdir()
        direct_paths = []
        for idx in range(3):
            p = multi_dir / f"direct_{idx}.bin"
            p.write_bytes(b"123")
            direct_paths.append(str(p))
        direct_updates = []
        manual_drafts.build_and_preview(
            drafts.DraftBuildRequest(
                account_id=acc_id,
                remote_directory="/多文件直选",
                paths=direct_paths,
            ),
            progress=lambda phase, **counts: direct_updates.append((phase, counts)),
        )
        assert ("files", {"done": 3, "total": 3}) in direct_updates
    finally:
        database.close()


def test_list_overview_and_batch_members_omit_repeated_manifest_while_details_keep_it(
    config, tmp_path
):
    import threading
    from sqlalchemy import event

    cfg = replace(config, baidu=_make_baidu_config(tmp_path))
    app = create_app(cfg)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        with app.state.database.transaction() as conn:
            conn.execute(
                insert(db.accounts).values(
                    [
                        dict(
                            id=uid(),
                            platform="fake",
                            reference="acc-fake-slim",
                            display_name="FakeSlim",
                            concurrency_limit=1,
                            remote_user_id=None,
                            credential_reference=None,
                            enabled=True,
                        ),
                        dict(
                            id=uid(),
                            platform="baidu",
                            reference="acc-bdu-slim",
                            display_name="BaiduSlim",
                            concurrency_limit=1,
                            remote_user_id="112233",
                            credential_reference="cred-slim",
                            enabled=True,
                        ),
                    ]
                )
            )

        # 1. 提交一个 10 文件 + 2 目录的百度 file_set 批次（存储方式为 manifest_batch_id）
        bdu_dir = tmp_path / "bdu_slim"
        (bdu_dir / "sub").mkdir(parents=True)
        files_meta = []
        unit_files = []
        for i in range(10):
            rel = f"sub/f{i:02d}.bin"
            (bdu_dir / rel).write_bytes(b"abc")
            files_meta.append({"id": f"f{i}", "path": rel})
            unit_files.append({"asset": f"f{i}", "relative_path": rel})
        bdu_yaml = bdu_dir / "upload.yaml"
        bdu_ver = _write_yaml(
            bdu_yaml,
            {
                "version": 2,
                "work": {"id": uid(), "ready": True, "title": "瘦身批次"},
                "assets": {"files": files_meta},
                "upload_units": [
                    {
                        "id": "u1",
                        "mode": "file_set",
                        "directories": [{"id": "d1", "relative_path": "sub"}],
                        "files": unit_files,
                        "targets": [
                            {
                                "platform": "baidu",
                                "account": "acc-bdu-slim",
                                "enabled": True,
                                "options": {"remote_directory": "/瘦身", "conflict_policy": "fail"},
                            }
                        ],
                    }
                ],
            },
        )
        r_bdu = client.post(
            "/api/v1/submissions",
            headers={"Idempotency-Key": uid()},
            json={
                "manifest_path": str(bdu_yaml),
                "asset_root": str(bdu_dir),
                "expected_version": bdu_ver,
            },
        )
        assert r_bdu.status_code == 201
        bdu_receipt = r_bdu.json()
        batch_id = bdu_receipt["batch_id"]
        bdu_work_id = bdu_receipt["work_id"]
        bdu_task_id = bdu_receipt["task_ids"][0]
        bdu_dir_id = bdu_receipt["directory_operation_ids"][0]

        # 2. 提交一个 Fake 非批次任务（存储方式为内联 snapshot.manifest）
        fake_dir = tmp_path / "fake_slim"
        fake_dir.mkdir()
        (fake_dir / "v1.mp4").write_bytes(b"vid")
        fake_yaml = fake_dir / "upload.yaml"
        fake_ver = _write_yaml(
            fake_yaml,
            {
                "version": 1,
                "work": {"id": uid(), "ready": True, "title": "瘦身单任务"},
                "assets": {"videos": [{"id": "v1", "path": "v1.mp4"}]},
                "upload_units": [
                    {
                        "id": "u1",
                        "mode": "independent",
                        "videos": ["v1"],
                        "targets": [
                            {"platform": "fake", "account": "acc-fake-slim", "enabled": True}
                        ],
                    }
                ],
            },
        )
        r_fake = client.post(
            "/api/v1/submissions",
            headers={"Idempotency-Key": uid()},
            json={
                "manifest_path": str(fake_yaml),
                "asset_root": str(fake_dir),
                "expected_version": fake_ver,
            },
        )
        assert r_fake.status_code == 201
        fake_task_id = r_fake.json()["task_ids"][0]

        batch_queries = []

        def listener(conn, cursor, statement, params, context, executemany):
            if threading.current_thread().name == "baidu-jobs":
                return
            sql = statement.lstrip().upper()
            if sql.startswith("SELECT") and "SUBMISSION_BATCHES" in sql:
                batch_queries.append(sql)

        # GET /batches/{id}: 顶层保留完整 manifest_snapshot，成员不含 manifest 也不含 manifest_batch_id
        batch_resp = client.get(f"/api/v1/batches/{batch_id}")
        assert batch_resp.status_code == 200
        batch_data = batch_resp.json()
        top_manifest = batch_data["manifest_snapshot"]
        top_manifest = top_manifest.get("manifest", top_manifest)
        assert top_manifest["work"]["title"] == "瘦身批次"
        assert len(batch_data["tasks"]) == 10
        assert len(batch_data["directory_operations"]) == 2
        for member in batch_data["tasks"] + batch_data["directory_operations"]:
            assert "manifest" not in member["snapshot"]
            assert "manifest_batch_id" not in member["snapshot"]

        # GET /tasks, GET /works/{id}/tasks, GET /system/overview: 不回查 submission_batches，也不含 manifest
        event.listen(app.state.database.engine, "before_cursor_execute", listener)
        try:
            tasks_resp = client.get("/api/v1/tasks?limit=50")
            work_tasks_resp = client.get(f"/api/v1/works/{bdu_work_id}/tasks?limit=50")
            overview_resp = client.get("/api/v1/system/overview")
        finally:
            event.remove(app.state.database.engine, "before_cursor_execute", listener)

        assert not batch_queries, batch_queries
        for resp, items in (
            (tasks_resp, tasks_resp.json()["items"]),
            (work_tasks_resp, work_tasks_resp.json()["items"]),
            (
                overview_resp,
                overview_resp.json()["recent_tasks"] + overview_resp.json()["incidents"],
            ),
        ):
            assert resp.status_code == 200
            assert items
            for row in items:
                assert "manifest" not in row["snapshot"]
                assert "manifest_batch_id" not in row["snapshot"]

        # 单条详情：GET /tasks/{id}（百度与 Fake）和 GET /directory-operations/{id} 完整保留 snapshot.manifest
        for url, expected_title in (
            (f"/api/v1/tasks/{bdu_task_id}", "瘦身批次"),
            (f"/api/v1/tasks/{fake_task_id}", "瘦身单任务"),
            (f"/api/v1/directory-operations/{bdu_dir_id}", "瘦身批次"),
        ):
            detail = client.get(url)
            assert detail.status_code == 200
            snap = detail.json()["snapshot"]
            assert snap["manifest"]["work"]["title"] == expected_title
            assert "manifest_batch_id" not in snap
