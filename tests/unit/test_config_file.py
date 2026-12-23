"""统一 JSON 运行配置文件加载与去环境变量契约测试。"""

import json
import sys

import pytest

from upload_platform.config import Config
from upload_platform.domain.core import Problem
from upload_platform.infrastructure import files as file_infra


def _write_json(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def test_config_from_file_defaults_and_round_trip(tmp_path):
    data_dir = tmp_path / "core"
    cfg_path = _write_json(tmp_path / "config.json", {"data_dir": str(data_dir)})
    loaded = Config.from_file(cfg_path)
    assert loaded.data_dir == data_dir
    assert loaded.api_url == "http://127.0.0.1:8765"
    assert loaded.handshake_timeout == 30
    assert loaded.baidu_inspect_timeout == 45
    assert loaded.baidu_query_timeout == 60
    assert loaded.max_manifest_bytes == file_infra.DEFAULT_MAX_MANIFEST_BYTES

    round_trip_path = _write_json(tmp_path / "round-trip.json", loaded.to_file_dict())
    reloaded = Config.from_file(round_trip_path)
    assert reloaded == loaded


def test_config_from_file_loads_all_optional_fields_and_engines(tmp_path):
    bili_caps = _write_json(
        tmp_path / "bili-caps.json",
        {"protocol_version": 1, "engine_build_id": "bue-1", "submit_api": "web"},
    )
    bili_cfg = _write_json(
        tmp_path / "engine.json",
        {
            "executable": sys.executable,
            "build_id": "bue-1",
            "state_root": str(tmp_path / "bili-private"),
            "capabilities_file": str(bili_caps),
        },
    )
    baidu_caps = _write_json(
        tmp_path / "baidu-caps.json",
        {
            "protocol_version": 1,
            "engine_build_id": "bdu-1",
            "chunk_concurrency": 1,
            "implemented_conflict_fail": True,
        },
    )
    baidu_cfg = _write_json(
        tmp_path / "baidu-engine.json",
        {
            "executable": sys.executable,
            "build_id": "bdu-1",
            "state_root": str(tmp_path / "baidu-private"),
            "capabilities_file": str(baidu_caps),
        },
    )
    cfg_path = _write_json(
        tmp_path / "full.json",
        {
            "data_dir": str(tmp_path / "core"),
            "api_url": "http://127.0.0.1:18765",
            "heartbeat_seconds": 5,
            "lease_seconds": 20,
            "handshake_timeout": 25,
            "cancel_timeout": 8,
            "execution_timeout": 120,
            "baidu_inspect_timeout": 50,
            "baidu_query_timeout": 70,
            "poll_seconds": 0.2,
            "busy_timeout_ms": 4000,
            "max_manifest_bytes": 2 * 1024 * 1024,
            "requests_dir": str(tmp_path / "reqs"),
            "dashboard_dir": str(tmp_path / "dash"),
            "bilibili_config": str(bili_cfg),
            "baidu_config": str(baidu_cfg),
        },
    )
    loaded = Config.from_file(cfg_path)
    assert loaded.api_url == "http://127.0.0.1:18765"
    assert loaded.handshake_timeout == 25
    assert loaded.baidu_inspect_timeout == 50
    assert loaded.baidu_query_timeout == 70
    assert loaded.busy_timeout_ms == 4000
    assert loaded.max_manifest_bytes == 2 * 1024 * 1024
    assert loaded.requests_dir == tmp_path / "reqs"
    assert loaded.dashboard_dir == tmp_path / "dash"
    assert loaded.bilibili.build_id == "bue-1"
    assert loaded.baidu.build_id == "bdu-1"


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"data_dir": "relative/path"},
        {"data_dir": "\\\\server\\share\\data"},
        {"data_dir": "C:/abs:stream"},
        {"data_dir": "\\rooted-without-drive"},
        {"data_dir": "C:/abs", "unknown_field": 1},
        {"data_dir": "C:/abs", "api_url": None},
        {"data_dir": "C:/abs", "handshake_timeout": None},
        {"data_dir": "C:/abs", "busy_timeout_ms": None},
        {"data_dir": "C:/abs", "max_manifest_bytes": None},
        {"data_dir": "C:/abs", "handshake_timeout": True},
        {"data_dir": "C:/abs", "baidu_inspect_timeout": 0},
        {"data_dir": "C:/abs", "baidu_query_timeout": -1},
        {"data_dir": "C:/abs", "busy_timeout_ms": -1},
        {"data_dir": "C:/abs", "max_manifest_bytes": 16 * 1024 * 1024 + 1},
        {"data_dir": "C:/abs", "bilibili_config": "relative/engine.json"},
        {"data_dir": "C:/abs", "baidu_config": 123},
    ],
)
def test_config_from_file_rejects_invalid_payloads(tmp_path, payload):
    cfg_path = _write_json(tmp_path / "bad.json", payload)
    with pytest.raises(Problem) as exc:
        Config.from_file(cfg_path)
    assert exc.value.code == "configuration"


def test_config_from_file_rejects_missing_and_non_object(tmp_path):
    with pytest.raises(Problem) as missing:
        Config.from_file(tmp_path / "missing.json")
    assert missing.value.code == "configuration"

    array_path = tmp_path / "array.json"
    array_path.write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(Problem) as non_object:
        Config.from_file(array_path)
    assert non_object.value.code == "configuration"


def test_env_configuration_helpers_are_removed():
    assert not hasattr(Config, "from_env")
    assert not hasattr(file_infra, "manifest_limit_from_env")


def test_cli_requires_explicit_config_file(capsys):
    from upload_platform.cli.main import main

    with pytest.raises(SystemExit) as exited:
        main(["--json", "doctor"])
    assert exited.value.code == 2
    payload = json.loads(capsys.readouterr().err)
    assert payload["code"] == "configuration"
    assert "--config" in payload["message"]


def test_cli_work_register_honors_config_max_manifest_bytes(tmp_path, capsys):
    from upload_platform.cli.main import main

    work_dir = tmp_path / "work"
    work_dir.mkdir()
    (work_dir / "upload.yaml").write_text(
        "version: 1\nwork:\n  title: " + ("a" * 300) + "\n", encoding="utf-8"
    )
    cfg_path = _write_json(
        tmp_path / "small-limit.json",
        {"data_dir": str(tmp_path / "core"), "max_manifest_bytes": 128},
    )
    with pytest.raises(SystemExit) as exited:
        main(["--json", "--config", str(cfg_path), "work", "register", "--dir", str(work_dir)])
    assert exited.value.code == 2
    payload = json.loads(capsys.readouterr().err)
    assert payload["code"] == "invalid_manifest"
    assert "128" in payload["message"] or "上限" in payload["message"]
