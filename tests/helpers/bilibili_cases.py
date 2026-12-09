import json
from pathlib import Path
import sys

from conftest import save_manifest


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def write_fixture_engine_config(
    tmp_path,
    *,
    executable=None,
    build_id="core-protocol-v1-fixture",
    state_dir_name="private",
    capabilities_extra=None,
    allow_self_only=False,
    control_payload=None,
):
    """统一写出模拟 B 站引擎的 capabilities.json、engine.json 与 control.json。"""
    capabilities = tmp_path / "capabilities.json"
    config = tmp_path / "engine.json"
    control = tmp_path / "control.json"
    caps_data = {
        "protocol_version": 1,
        "engine_build_id": build_id,
        "submit_api": "web",
        "login_interaction": {
            "version": 1,
            "modes": ["terminal", "machine"],
            "image_type": "image/png",
        },
    }
    if capabilities_extra:
        caps_data.update(capabilities_extra)
    write_json(capabilities, caps_data)

    engine_data = {
        "executable": str(executable or sys.executable),
        "build_id": build_id,
        "state_root": str(tmp_path / state_dir_name),
        "capabilities_file": str(capabilities),
        "allow_test_engine": True,
        "test_arguments": [str(Path(__file__).with_name("bilibili_fixture.py"))],
    }
    if allow_self_only:
        engine_data["allow_self_only"] = True
    write_json(config, engine_data)
    write_json(control, control_payload or {})
    return config, control


def prepare_bilibili_fixture_cases(tmp_path, work_factory):
    """准备单 P 与多 P 两个普通 B 站测试作品及本地 Fixture 引擎配置。"""
    build = "core-protocol-v1-fixture"
    specs = {
        "single": ("单 P 验证样片", ["第一段"]),
        "multi": ("多 P 验证样片", ["第一段", "第二段"]),
    }
    cases = {}
    for name, (title, part_titles) in specs.items():
        directory, manifest = work_factory(directory=tmp_path / "works" / name)
        manifest["work"].update(title=title, description="合成测试片", tags=["测试"])
        unit = manifest["upload_units"][0]
        unit["metadata_overrides"] = {}
        unit["targets"] = [
            {
                "platform": "bilibili",
                "account": "bilibili:42",
                "options": {"category_id": 171, "copyright": 1, "publish_mode": "public"},
            }
        ]
        if name == "single":
            manifest["work"].pop("cover", None)
            unit.update(mode="independent", videos=["v1"])
        for part_title, video in zip(part_titles, manifest["assets"]["videos"]):
            video["metadata"] = {"title": part_title}
            video.pop("subtitles", None)
        save_manifest(directory, manifest)
        cases[name] = {"directory": str(directory), "work_id": manifest["work"]["id"]}
    write_json(
        tmp_path / "capabilities.json",
        {
            "protocol_version": 1,
            "engine_build_id": build,
            "submit_api": "web",
            "upload_ready": True,
            "verified_publish_modes": ["public"],
            "metadata_limits": {
                "title": 80,
                "part_title": 80,
                "description": 2000,
                "tag": 20,
                "tag_count": 10,
                "part_count": 100,
            },
        },
    )
    write_json(
        tmp_path / "engine.json",
        {
            "executable": sys.executable,
            "build_id": build,
            "state_root": str(tmp_path / "private"),
            "capabilities_file": str(tmp_path / "capabilities.json"),
            "allow_test_engine": True,
            "test_arguments": [str(Path(__file__).with_name("bilibili_fixture.py"))],
        },
    )
    write_json(tmp_path / "control.json", {})
    return cases
