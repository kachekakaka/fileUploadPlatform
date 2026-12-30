"""Regenerate public schemas from the actual Python contracts; no business DB opened."""

import argparse
import json
from pathlib import Path

from upload_platform.api.app import create_app
from upload_platform.application.contracts import (
    BaiduOptions,
    BilibiliOptions,
    FakeOptions,
    GDriveOptions,
    Manifest,
)
from upload_platform.adapters.baidu.protocol import BaiduMessage, BaiduResult
from upload_platform.adapters.bilibili.protocol import Message, Result
from upload_platform.adapters.gdrive.protocol import GDriveMessage, GDriveResult
from upload_platform.application.login_sessions import (
    LoginEvent,
    LoginRequest,
    LoginView,
    AccountSummary,
)
from upload_platform.config import Config
from upload_platform.execution.protocol import HostRequest, HostEvent, HostResult, Command


def main(argv=None):
    parser = argparse.ArgumentParser(description="导出公开 OpenAPI 与 JSON Schema 契约")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--config", type=Path, help="运行配置文件绝对路径")
    source.add_argument("--data-dir", type=Path, help="仅用于构造契约的临时绝对数据目录")
    args = parser.parse_args(argv)

    destination = Path(__file__).resolve().parents[1] / "schemas"
    destination.mkdir(exist_ok=True)
    config = Config.from_file(args.config) if args.config else Config(args.data_dir)
    assets = {"openapi.json": create_app(config).openapi()}
    for name, model in [
        ("manifest-v1", Manifest),
        ("fake-options-v1", FakeOptions),
        ("bilibili-options-v1", BilibiliOptions),
        ("baidu-options-v1", BaiduOptions),
        ("gdrive-options-v1", GDriveOptions),
        ("bilibili-event-v1", Message),
        ("bilibili-result-v1", Result),
        ("baidu-event-v1", BaiduMessage),
        ("baidu-result-v1", BaiduResult),
        ("gdrive-event-v1", GDriveMessage),
        ("gdrive-result-v1", GDriveResult),
        ("login-event-v1", LoginEvent),
        ("login-request-v1", LoginRequest),
        ("login-session-v1", LoginView),
        ("account-summary-v1", AccountSummary),
        ("host-request-v1", HostRequest),
        ("host-event-v1", HostEvent),
        ("host-result-v1", HostResult),
        ("host-command-v1", Command),
    ]:
        assets[name + ".json"] = model.model_json_schema()
    for name, body in assets.items():
        (destination / name).write_text(
            json.dumps(body, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )


if __name__ == "__main__":
    main()
