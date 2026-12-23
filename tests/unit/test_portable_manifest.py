"""便携包 release.json 的 control_start_timeout_sec 推导与校验单测。"""

import json

import pytest

from upload_platform.domain.core import Problem
from upload_platform.portable import (
    CHECK_IMAGE_TIMEOUT,
    ROLES,
    WAIT_READY_TIMEOUT,
    Portable,
    control_start_timeout_sec,
)


def test_control_start_timeout_sec_derives_from_constants():
    assert control_start_timeout_sec(1) == CHECK_IMAGE_TIMEOUT + len(ROLES) * WAIT_READY_TIMEOUT
    assert control_start_timeout_sec(1) == 150
    assert control_start_timeout_sec(2) == 2 * CHECK_IMAGE_TIMEOUT + len(ROLES) * WAIT_READY_TIMEOUT
    assert control_start_timeout_sec(2) == 180


@pytest.mark.parametrize("bad_count", [0, -1, True, False, 1.5, "2", None])
def test_control_start_timeout_sec_rejects_invalid_engine_count(bad_count):
    with pytest.raises(ValueError):
        control_start_timeout_sec(bad_count)


def test_bundle_declarations_validates_optional_control_start_timeout_sec(tmp_path):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    home = tmp_path / "home"
    manager = Portable(bundle, home)

    base = {
        "release": "fileUploadPlatform-0.2.0-windows-x64-portable-dual-test",
        "engine_build_id": "bue-0.2.0-dev7",
        "baidu_engine_build_id": "bdu-0.2.0",
    }
    # 1. 兼容旧包：缺省 control_start_timeout_sec 时正常解析并返回 None
    (bundle / "release.json").write_text(json.dumps(base), encoding="utf-8")
    legacy = manager.bundle_declarations()
    assert legacy["control_start_timeout_sec"] is None

    # 2. 新包声明正整数时原样校验通过
    (bundle / "release.json").write_text(
        json.dumps({**base, "control_start_timeout_sec": 180}), encoding="utf-8"
    )
    declared = manager.bundle_declarations()
    assert declared["control_start_timeout_sec"] == 180

    # 3. 非法类型或非正整数按损坏清单 fail-closed 拒绝
    for invalid in (None, 0, -5, True, False, 180.5, "180"):
        (bundle / "release.json").write_text(
            json.dumps({**base, "control_start_timeout_sec": invalid}), encoding="utf-8"
        )
        with pytest.raises(Problem) as exc:
            manager.bundle_declarations()
        assert exc.value.code == "portable_release"
