"""Google Drive 引擎配置、三引擎隔离、协议校验与多平台清单契约单元测试。"""

from dataclasses import replace
import json
from pathlib import Path
import sys
from uuid import uuid4

import pytest

from upload_platform.adapters.baidu.config import BaiduEngineConfig
from upload_platform.adapters.bilibili.config import EngineConfig
from upload_platform.adapters.gdrive.config import GDriveEngineConfig
from upload_platform.adapters.gdrive.protocol import (
    GDriveMessage,
    GDriveResult,
    identity,
    validate_gdrive_receipt,
    verify_result,
)
from upload_platform.adapters.registry import get_platform, probe_engine_capabilities
from upload_platform.application.contracts import DirectoryResolutionRequest, Manifest
from upload_platform.config import Config
from upload_platform.domain.core import Problem
from upload_platform.infrastructure.diagnostics import sanitize_text
from upload_platform.infrastructure.engine_isolation import EngineIsolation


def _write_caps(path: Path, build_id: str = "gdu-0.1.0-fixture", *, fixture: bool = True) -> Path:
    path.write_text(
        json.dumps(
            {
                "protocol_version": 1,
                "engine_build_id": build_id,
                "fixture_mode": fixture,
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
                "verified_supervised_exec": not fixture,
            }
        ),
        encoding="utf-8",
    )
    return path


def _write_oauth_client(path: Path) -> Path:
    path.write_text(
        json.dumps(
            {
                "installed": {
                    "client_id": "123456-test.apps.googleusercontent.com",
                    "client_secret": "GOCSPX-top-secret-do-not-leak",
                }
            }
        ),
        encoding="utf-8",
    )
    return path


def test_gdrive_engine_config_oauth_client_bounds_proxy_redaction_and_four_root_isolation(
    tmp_path: Path,
):
    caps = _write_caps(tmp_path / "gdrive_caps.json")
    oauth_file = _write_oauth_client(tmp_path / "oauth_client.json")

    cfg = GDriveEngineConfig(
        executable=Path(sys.executable),
        build_id="gdu-0.1.0-fixture",
        state_root=tmp_path / "gdrive-private",
        capabilities_file=caps,
        oauth_client_file=oauth_file,
        proxy_url="socks5://proxyuser:SuperSecretProxyPass99@127.0.0.1:17891",
        allow_test_engine=True,
    )
    assert cfg.oauth_client_status() is None
    assert cfg.capabilities()["engine_build_id"] == "gdu-0.1.0-fixture"
    # repr / str 严禁泄露代理内嵌密码
    assert "SuperSecretProxyPass99" not in repr(cfg)
    assert "SuperSecretProxyPass99" not in str(cfg)

    # 非法代理 URL 报错信息中也严禁回显内嵌凭据明文
    with pytest.raises(Problem) as bad_proxy_exc:
        GDriveEngineConfig(
            executable=Path(sys.executable),
            build_id="gdu-0.1.0-fixture",
            state_root=tmp_path / "gdrive-private",
            capabilities_file=caps,
            oauth_client_file=oauth_file,
            proxy_url="ftp://user:LeakMeNever123@127.0.0.1:21",
            allow_test_engine=True,
        )
    assert bad_proxy_exc.value.code == "configuration"
    assert "LeakMeNever123" not in bad_proxy_exc.value.message

    # 拒绝相对路径、UNC 与超过 64 KiB 的 oauth_client_file
    with pytest.raises(Problem, match="绝对路径"):
        GDriveEngineConfig(
            executable=Path(sys.executable),
            build_id="gdu-0.1.0-fixture",
            state_root=tmp_path / "gdrive-private",
            capabilities_file=caps,
            oauth_client_file=Path("relative/oauth.json"),
            allow_test_engine=True,
        )

    oversized = tmp_path / "oversized_oauth.json"
    oversized.write_bytes(b"{" + b" " * 66000 + b"}")
    oversized_cfg = GDriveEngineConfig(
        executable=Path(sys.executable),
        build_id="gdu-0.1.0-fixture",
        state_root=tmp_path / "gdrive-private",
        capabilities_file=caps,
        oauth_client_file=oversized,
        allow_test_engine=True,
    )
    assert oversized_cfg.oauth_client_status() == "oauth_client_invalid"

    # 尚未放置 oauth_client.json 时允许加载运行配置并诚实报告 oauth_client_not_configured
    missing_oauth_cfg = replace(cfg, oauth_client_file=tmp_path / "not_created_yet.json")
    assert missing_oauth_cfg.oauth_client_status() == "oauth_client_not_configured"

    # 四目录（Core / Bilibili / Baidu / GDrive）两两严格分离校验 + JSON 配置文件往返
    bili_caps = tmp_path / "bili_caps.json"
    bili_caps.write_text("{}", encoding="utf-8")
    bili_cfg = EngineConfig(
        executable=Path(sys.executable),
        build_id="bue-0.1.0",
        state_root=tmp_path / "bili-private",
        capabilities_file=bili_caps,
    )
    baidu_caps = tmp_path / "baidu_caps.json"
    baidu_caps.write_text("{}", encoding="utf-8")
    baidu_cfg = BaiduEngineConfig(
        executable=Path(sys.executable),
        build_id="bdu-0.1.0",
        state_root=tmp_path / "baidu-private",
        capabilities_file=baidu_caps,
    )
    core_cfg = Config(
        data_dir=tmp_path / "core",
        bilibili=bili_cfg,
        baidu=baidu_cfg,
        gdrive=cfg,
    )
    assert core_cfg.gdrive == cfg

    # 与百度 state_root 重叠必须拒绝
    with pytest.raises(Problem, match="分离"):
        Config(
            data_dir=tmp_path / "core",
            baidu=baidu_cfg,
            gdrive=replace(cfg, state_root=tmp_path / "baidu-private" / "nested"),
        )

    # Config.from_file 支持 gdrive_config
    gdrive_json = tmp_path / "gdrive-engine.json"
    gdrive_json.write_text(
        json.dumps(
            {
                "executable": str(sys.executable),
                "build_id": "gdu-0.1.0-fixture",
                "state_root": str(tmp_path / "gdrive-private"),
                "capabilities_file": str(caps),
                "oauth_client_file": str(oauth_file),
                "proxy_url": "http://127.0.0.1:17891",
                "allow_test_engine": True,
            }
        ),
        encoding="utf-8",
    )
    runtime_json = tmp_path / "runtime-config.json"
    runtime_json.write_text(
        json.dumps(core_cfg.to_file_dict(gdrive_config=gdrive_json)),
        encoding="utf-8",
    )
    loaded = Config.from_file(runtime_json)
    assert loaded.gdrive is not None
    assert loaded.gdrive.proxy_url == "http://127.0.0.1:17891"
    prefetched = probe_engine_capabilities(loaded)
    assert "gdrive" in prefetched and prefetched["gdrive"][1] is None


def test_three_engine_isolation_locks_gdrive_without_blocking_bilibili_or_baidu():
    instance = str(uuid4())
    builds_3 = {"bilibili": "bue-1", "baidu": "bdu-1", "gdrive": "gdu-1"}
    iso = EngineIsolation(instance, builds_3, lambda _: None)
    iso.busy("gdu-1", 32)
    assert iso.paused() == ("gdrive",)
    assert iso.reason("gdrive") == "engine_unavailable"
    assert iso.reason("bilibili") is None
    assert iso.reason("baidu") is None
    warn_3 = iso.warning()
    assert "Google Drive引擎暂不可用" in warn_3
    assert "B 站可用" in warn_3 and "百度网盘可用" in warn_3

    # 双引擎包未配置 gdrive 时，告警文案不得混入未声明的 Google Drive
    instance_2 = str(uuid4())
    iso_2 = EngineIsolation(instance_2, {"bilibili": "bue-1", "baidu": "bdu-1"}, lambda _: None)
    iso_2.busy("bdu-1", 32)
    warn_2 = iso_2.warning()
    assert "百度网盘引擎暂不可用" in warn_2
    assert "Google Drive" not in warn_2


def test_gdrive_protocol_20_digit_uid_receipt_validation_and_diagnostics_redaction():
    spec = get_platform("gdrive")
    assert spec.allowed_modes == frozenset({"file_set"})
    assert spec.min_concurrency == 1 and spec.max_concurrency == 1
    assert spec.supports_directories is True

    task_id = str(uuid4())
    att_id = str(uuid4())
    exec_id = str(uuid4())
    op_id = str(uuid4())
    # 真实 Google 20 位无符号 permissionId（超出 i64::MAX）
    live_uid = "16789980335158611646"
    attempt = {
        "id": att_id,
        "task_id": task_id,
        "execution_id": exec_id,
        "fence": 1,
        "host_sequence": 3,
        "permission_at": 100.0,
        "execution": {
            "engine_build_id": "gdu-0.1.0-fixture",
            "expected_uid": live_uid,
            "remote_path": "/备份/video.mp4",
            "observed_events": {},
        },
    }
    ident = identity("task", attempt, op_id)
    rc = {
        "platform": "gdrive",
        "owner_kind": "task",
        "operation_id": op_id,
        "verified_uid": live_uid,
        "remote_path": "/备份/video.mp4",
        "remote_fs_id": "1g0Rncq_wuPiGpHNfrnuUOzdoB9cVLgGE",
        "size": 786432,
        "md5": "0791083cb15d6f8f36fc4868efabb7a8",
        "source": "resumable_commit",
        "verified_at": 1700000000,
        "resumed_chunks": 2,
        "uploaded_chunks": 1,
    }
    validate_gdrive_receipt(
        rc,
        owner_kind="task",
        operation_id=op_id,
        expected_uid=live_uid,
        remote_path="/备份/video.mp4",
    )

    history = [
        GDriveMessage(
            identity=ident,
            engine_build_id="gdu-0.1.0-fixture",
            type="progress",
            sequence=1,
            phase="accepted",
            at=100.0,
            details={"already_accepted": False, "op_state": "accepted"},
        ),
        GDriveMessage(
            identity=ident,
            engine_build_id="gdu-0.1.0-fixture",
            type="progress",
            sequence=2,
            phase="permitted",
            at=101.0,
            details={},
        ),
        GDriveMessage(
            identity=ident,
            engine_build_id="gdu-0.1.0-fixture",
            type="progress",
            sequence=3,
            phase="create_intent",
            at=102.0,
            details={"completed_chunks": 2, "total_chunks": 3, "file_size": 786432},
        ),
        GDriveMessage(
            identity=ident,
            engine_build_id="gdu-0.1.0-fixture",
            type="progress",
            sequence=4,
            phase="finished",
            at=103.0,
            details={"outcome": "succeeded", "submission_state": "accepted"},
        ),
    ]
    raw_result = {
        "identity": ident,
        "engine_build_id": "gdu-0.1.0-fixture",
        "type": "result",
        "sequence": 5,
        "verified_uid": live_uid,
        "outcome": "succeeded",
        "submission_state": "accepted",
        "error": None,
        "receipt": rc,
        "history": [m.model_dump() for m in history],
    }
    parsed = verify_result(raw_result, "task", attempt, op_id)
    assert isinstance(parsed, GDriveResult)
    assert parsed.receipt["remote_fs_id"] == "1g0Rncq_wuPiGpHNfrnuUOzdoB9cVLgGE"

    # 脱敏校验：覆盖大小写 socks5/http 凭据、session_uri 与 client_secret
    dirty = (
        "proxy=socks5://u:MyProxyPass@127.0.0.1:1080 "
        "upper=SOCKS5://u:UpperProxyPass@127.0.0.1:1080 "
        "http_upper=HTTP://u:UpperHttpPass@127.0.0.1:7890 "
        '{"session_uri": "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id=SECRET_UPLOAD_TOKEN", '
        '"client_secret": "GOCSPX-RealSecretValue"}'
    )
    cleaned = sanitize_text(dirty, max_chars=600)
    assert "MyProxyPass" not in cleaned
    assert "UpperProxyPass" not in cleaned
    assert "UpperHttpPass" not in cleaned
    assert "SECRET_UPLOAD_TOKEN" not in cleaned
    assert "GOCSPX-RealSecretValue" not in cleaned


def test_manifest_supports_three_platforms_sharing_assets_and_directory_resolution_remote_fs_id():
    manifest = Manifest.model_validate(
        {
            "version": 2,
            "work": {"id": str(uuid4()), "ready": True, "title": "三平台共享原件"},
            "assets": {
                "videos": [{"id": "v1", "path": "part1.mp4"}],
                "files": [{"id": "f1", "path": "notes.txt"}],
            },
            "upload_units": [
                {
                    "id": "bili_video",
                    "mode": "multipart",
                    "videos": ["v1"],
                    "targets": [
                        {
                            "platform": "bilibili",
                            "account": "bili-main",
                            "options": {
                                "category_id": 17,
                                "copyright": 1,
                                "publish_mode": "self_only",
                            },
                        }
                    ],
                },
                {
                    "id": "cloud_backup",
                    "mode": "file_set",
                    "files": [
                        {"asset": "v1", "relative_path": "part1.mp4"},
                        {"asset": "f1", "relative_path": "notes.txt"},
                    ],
                    "targets": [
                        {
                            "platform": "baidu",
                            "account": "baidu-main",
                            "options": {"remote_directory": "/备份", "conflict_policy": "fail"},
                        },
                        {
                            "platform": "gdrive",
                            "account": "gdrive-main",
                            "options": {
                                "remote_directory": "/备份",
                                "remote_directory_id": "1xAoxNRr7hzRDebpphmJe5QKKSX3K4Rlj",
                                "conflict_policy": "fail",
                            },
                        },
                    ],
                },
            ],
        }
    )
    assert len(manifest.upload_units[1].targets) == 2

    req = DirectoryResolutionRequest(
        conclusion="succeeded",
        reason="已在 Google 云盘网页核对文件夹存在",
        evidence_refs=["https://drive.google.com/drive/folders/1xAoxNRr7hzRDebpphmJe5QKKSX3K4Rlj"],
        expected_version=2,
        remote_fs_id="1xAoxNRr7hzRDebpphmJe5QKKSX3K4Rlj",
    )
    assert req.remote_fs_id == "1xAoxNRr7hzRDebpphmJe5QKKSX3K4Rlj"
