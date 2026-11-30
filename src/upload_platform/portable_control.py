"""Windowless, one-command/one-JSON contract for the MuMu launcher."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import traceback

from upload_platform.domain.core import Problem
from upload_platform.portable import Portable, is_deployment_id


class Arguments(argparse.ArgumentParser):
    def error(self, message):
        raise Problem("invalid_arguments", "启停参数无效，请核对动作、绝对目录和部署编号")


MESSAGES = {
    "started": "上传后台已就绪",
    "reused": "已复用原上传后台",
    "repaired": "已补齐缺少的后台进程，上传后台已就绪",
    "stopped": "上传后台已正常退出",
    "already_stopped": "此部署的上传后台已经退出",
}


def main():
    result = {
        "version": 1,
        "ok": False,
        "status": "error",
        "data_dir": None,
        "log_dir": None,
        "control_log": None,
    }
    diagnostic = None
    try:
        home = Path(os.environ["LOCALAPPDATA"]) / "fileUploadPlatform/MuMu"
        result["control_log"] = str(home / "control.log")
        parser = Arguments(add_help=False, allow_abbrev=False)
        parser.add_argument("action", choices=("start", "stop"))
        parser.add_argument("--bundle", required=True, type=Path)
        parser.add_argument("--data-dir", required=True, type=Path)
        parser.add_argument("--expected-deployment")
        args = parser.parse_args()
        result["data_dir"] = str(args.data_dir)
        result["log_dir"] = str(args.data_dir / "logs")
        if not args.bundle.is_absolute() or not args.data_dir.is_absolute():
            raise Problem("invalid_arguments", "程序目录和上传数据目录必须是绝对路径")
        expected = args.expected_deployment
        if (expected is not None or args.action == "stop") and not is_deployment_id(expected):
            raise Problem("invalid_arguments", "请提供当前工作区绑定的有效部署编号")
        manager = Portable(args.bundle, home)
        action = manager.start if args.action == "start" else manager.stop
        result.update(action(data_dir=args.data_dir, expected_deployment=expected))
        result.update(ok=True, message=MESSAGES[result["status"]])
        exit_code = 0
    except Problem as exc:
        result.update(code=exc.code, message=exc.message)
        if exc.details:
            result["conflict"] = exc.details
        exit_code = {
            "invalid_arguments": 2,
            "portable_binding": 3,
            "portable_port": 4,
            "portable_conflict": 4,
            "portable_busy": 5,
        }.get(exc.code, 1)
    except Exception:
        result.update(
            code="portable_error", message="无法完成上传后台操作，请检查程序目录、运行记录和日志"
        )
        diagnostic = traceback.format_exc()
        exit_code = 1

    if result["control_log"]:
        path = Path(result["control_log"])
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as stream:
                stream.write(
                    json.dumps(
                        {
                            "time": datetime.now(timezone.utc).isoformat(),
                            **result,
                            "diagnostic": diagnostic,
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
        except OSError:
            result["control_log"] = None
    # ASCII JSON is also valid UTF-8 when invoked by an OEM-code-page console.
    print(json.dumps(result), flush=True)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
