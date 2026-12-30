import json
from pathlib import Path

import pytest

from upload_platform.adapters.baidu.config import BaiduEngineConfig
from upload_platform.adapters.bilibili.config import EngineConfig as BilibiliEngineConfig
from upload_platform.adapters.registry import (
    REGISTERED_PLATFORMS,
    get_platform,
    list_platform_descriptors,
)
from upload_platform.config import Config
from upload_platform.domain.core import Problem


def _make_baidu_config(tmp_path: Path, state_root: Path | None = None) -> BaiduEngineConfig:
    exe = tmp_path / "baidu-upload-engine.exe"
    exe.write_bytes(b"MZstub")
    caps_file = tmp_path / "baidu-capabilities.json"
    caps_file.write_text(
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
                "verified_real_account": True,
                "verified_conflict_fail": True,
                "verified_zero_byte": True,
                "verified_empty_dir": True,
                "verified_cross_process_resume": True,
                "verified_rapid_upload_return_type_2": False,
            }
        ),
        encoding="utf-8",
    )
    return BaiduEngineConfig(
        executable=exe,
        build_id="bdu-0.1.0-p0",
        capabilities_file=caps_file,
        state_root=state_root or (tmp_path / "baidu-private"),
    )


def test_registry_lists_explicit_platforms_and_rejects_unknown():
    assert REGISTERED_PLATFORMS == ("bilibili", "baidu", "gdrive", "fake")
    assert get_platform("bilibili").id == "bilibili"
    assert get_platform("baidu").id == "baidu"
    assert get_platform("gdrive").id == "gdrive"
    assert get_platform("fake").id == "fake"
    assert get_platform("baidu").allowed_modes == frozenset({"file_set"})
    assert get_platform("gdrive").allowed_modes == frozenset({"file_set"})
    assert get_platform("bilibili").allowed_modes == frozenset({"multipart", "independent"})

    with pytest.raises(Problem) as exc:
        get_platform("unknown_cloud")
    assert exc.value.code == "unsupported_platform"


def test_baidu_descriptor_honestly_reports_capabilities_and_unimplemented_execution(tmp_path):
    cfg = Config(tmp_path / "core")
    login_caps = {"gui_login": {"available": False, "reason": "engine_not_configured"}}
    descriptors = {
        item["id"]: item
        for item in list_platform_descriptors(
            cfg, login_caps, {"bilibili": 0, "baidu": 0, "fake": 1}
        )
    }
    assert set(descriptors) == {"bilibili", "baidu", "gdrive", "fake"}
    assert descriptors["gdrive"]["configured"] is False
    assert descriptors["gdrive"]["reason"] == "engine_not_configured"
    baidu = descriptors["baidu"]
    assert baidu["implemented"] is False
    assert baidu["configured"] is False
    assert baidu["enabled"] is False
    assert baidu["reason"] == "engine_not_configured"
    assert baidu["capabilities"]["file_set"] is True
    assert baidu["capabilities"]["conflict_fail"] is False
    assert baidu["capabilities"]["remote_query"] is False
    assert baidu["capabilities"]["remote_directory_browse"] is False
    assert baidu["capabilities"]["verified_execution"] is False
    assert baidu["capabilities"]["login"] is False

    # Configured engine still honestly reports execution_not_implemented in P1.
    cfg_with_baidu = Config(tmp_path / "core2", baidu=_make_baidu_config(tmp_path))
    descriptors2 = {
        item["id"]: item
        for item in list_platform_descriptors(
            cfg_with_baidu, login_caps, {"bilibili": 0, "baidu": 1, "fake": 1}
        )
    }
    baidu2 = descriptors2["baidu"]
    assert baidu2["configured"] is True
    assert baidu2["enabled"] is False
    assert baidu2["reason"] == "execution_not_implemented"
    assert baidu2["engine_build"] == "bdu-0.1.0-p0"
    assert baidu2["available_accounts"] == 1


def test_config_enforces_strict_root_separation_across_core_bilibili_and_baidu(tmp_path):
    core_dir = tmp_path / "core"
    bili_exe = tmp_path / "bili.exe"
    bili_exe.write_bytes(b"MZstub")
    bili_caps = tmp_path / "bili-caps.json"
    bili_caps.write_text("{}", encoding="utf-8")
    bili_cfg = BilibiliEngineConfig(
        executable=bili_exe,
        build_id="bue-1",
        capabilities_file=bili_caps,
        state_root=tmp_path / "bilibili-private",
    )

    # 1. Valid three-way separated directories succeed
    cfg = Config(
        core_dir, bilibili=bili_cfg, baidu=_make_baidu_config(tmp_path, tmp_path / "baidu-private")
    )
    assert cfg.baidu.build_id == "bdu-0.1.0-p0"

    # 2. Baidu state_root overlapping Core data_dir rejected
    with pytest.raises(Problem) as exc_core:
        Config(core_dir, baidu=_make_baidu_config(tmp_path, core_dir / "nested-baidu"))
    assert exc_core.value.code == "configuration"

    # 3. Baidu state_root overlapping Bilibili state_root rejected
    with pytest.raises(Problem) as exc_bili:
        Config(
            core_dir,
            bilibili=bili_cfg,
            baidu=_make_baidu_config(tmp_path, tmp_path / "bilibili-private" / "baidu"),
        )
    assert exc_bili.value.code == "configuration"


def test_baidu_registry_validates_account_binding_and_forbids_missing_engine(tmp_path):
    spec = get_platform("baidu")
    account = {
        "id": "acct-1",
        "platform": "baidu",
        "remote_user_id": "1516492853",
        "credential_reference": "1516492853-v1.json",
    }
    target = {
        "platform": "baidu",
        "account": "baidu:1516492853",
        "enabled": True,
        "options": {"remote_directory": "/备份", "conflict_policy": "fail"},
    }
    spec.bind_account(account, target)
    assert target["expected_uid"] == "1516492853"

    item = {
        "unit_id": "u1",
        "mode": "file_set",
        "item_key": "f1",
        "remote_path": "/备份/说明.txt",
        "target": target,
    }
    # Without configured Baidu engine, validation must reject with engine_not_configured.
    with pytest.raises(Problem) as exc:
        spec.validate_item(item, Config(tmp_path / "core-no-baidu"))
    assert exc.value.code == "engine_not_configured"

    # With configured Baidu engine, validation succeeds and stamps engine_build_id.
    cfg = Config(tmp_path / "core-with-baidu", baidu=_make_baidu_config(tmp_path))
    spec.validate_item(item, cfg)
    assert item["target"]["engine_build_id"] == "bdu-0.1.0-p0"
