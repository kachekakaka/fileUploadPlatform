"""仅用于本地自动化测试的双平台最小假引擎配置构造器（不访问真实平台）。"""

from dataclasses import replace
import json
from pathlib import Path

from upload_platform.adapters.baidu.config import BaiduEngineConfig
from upload_platform.adapters.bilibili.config import EngineConfig


def configure_stub_engines(database, tmp_path: Path, *, tag: str = "perf"):
    bili_dir = tmp_path / f"bili_eng_{tag}"
    bili_dir.mkdir(exist_ok=True)
    bili_exe = bili_dir / "bili.exe"
    bili_exe.write_bytes(b"MZ")
    bili_caps = bili_dir / "caps.json"
    bili_caps.write_text(
        json.dumps(
            {
                "protocol_version": 1,
                "engine_build_id": f"bili-{tag}-build",
                "submit_api": "web",
                "upload_ready": True,
                "verified_publish_modes": ["public"],
                "supports_self_only": True,
                "supports_hide_in_space": True,
                "verified_hide_in_space": True,
                "login_interaction": {
                    "version": 1,
                    "modes": ["terminal", "machine"],
                    "image_type": "image/png",
                },
            }
        ),
        encoding="utf-8",
    )
    bili_state = bili_dir / "state"
    bili_state.mkdir(exist_ok=True)

    baidu_dir = tmp_path / f"baidu_eng_{tag}"
    baidu_dir.mkdir(exist_ok=True)
    baidu_exe = baidu_dir / "baidu.exe"
    baidu_exe.write_bytes(b"MZ")
    baidu_caps = baidu_dir / "caps.json"
    baidu_caps.write_text(
        json.dumps(
            {
                "protocol_version": 1,
                "engine_build_id": f"baidu-{tag}-build",
                "chunk_concurrency": 1,
                "supervised_exec": True,
                "implemented_empty_dir": True,
                "implemented_zero_byte": True,
                "implemented_conflict_fail": True,
                "verified_supervised_exec": True,
                "login_interaction": {
                    "version": 1,
                    "modes": ["machine"],
                    "image_type": "image/png",
                },
            }
        ),
        encoding="utf-8",
    )
    baidu_state = baidu_dir / "state"
    baidu_state.mkdir(exist_ok=True)

    bili = EngineConfig(bili_exe, f"bili-{tag}-build", bili_state, bili_caps)
    baidu = BaiduEngineConfig(baidu_exe, f"baidu-{tag}-build", baidu_state, baidu_caps)
    database.config = replace(database.config, bilibili=bili, baidu=baidu)
    return bili, baidu
