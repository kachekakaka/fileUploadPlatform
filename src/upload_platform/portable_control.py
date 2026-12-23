"""Windowless, one-command/one-JSON contract for the MuMu launcher."""

import argparse
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import sys

from upload_platform.domain.core import Problem
from upload_platform.infrastructure.diagnostics import (
    format_exception_summary,
    format_sanitized_traceback,
    sanitize_text,
)
from upload_platform.portable import ADDRESS, Portable, is_deployment_id, validate_profile


class Arguments(argparse.ArgumentParser):
    def error(self, message):
        raise Problem("invalid_arguments", "启停参数无效，请核对动作、绝对目录、隔离配置和部署编号")


MESSAGES = {
    "started": "上传后台已就绪",
    "reused": "已复用原上传后台",
    "repaired": "已补齐缺少的后台进程，上传后台已就绪",
    "stopped": "上传后台已正常退出",
    "already_stopped": "此部署的上传后台已经退出",
    "upgraded": "数据库已一步升级至新版（格式 v7）并完成校验",
    "finalized": "已安全收尾中断的数据库升级并完成校验",
    "already_upgraded": "数据库已是新版（格式 v7），无需重复升级",
    "rolled_back": "已将数据库与配套配置恢复到升级前备份",
    "already_rolled_back": "此部署此前已完成升级回退",
}


class _DiagnosticCollector(logging.Handler):
    """在控制命令生命周期内接管告警日志：避免触发 lastResort 污染 stderr，并收集有界脱敏诊断供 control.log 留存。"""

    def __init__(self, *, limit: int = 8):
        super().__init__(level=logging.WARNING)
        self.limit = limit
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        if len(self.messages) >= self.limit:
            return
        try:
            text = sanitize_text(record.getMessage(), max_chars=300)
        except Exception:
            return
        if text:
            self.messages.append(text)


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
    collector = _DiagnosticCollector()
    root_logger = logging.getLogger()
    root_logger.addHandler(collector)
    try:
        parser = Arguments(add_help=False, allow_abbrev=False)
        parser.add_argument("action", choices=("start", "stop", "upgrade", "rollback"))
        parser.add_argument("--bundle", required=True, type=Path)
        parser.add_argument("--data-dir", required=True, type=Path)
        parser.add_argument("--expected-deployment")
        parser.add_argument("--profile", default="MuMu")
        parser.add_argument("--api-url", default=ADDRESS)
        parser.add_argument("--no-worker", action="store_true")
        args = parser.parse_args()
        profile = validate_profile(args.profile)
        home = Path(os.environ["LOCALAPPDATA"]) / "fileUploadPlatform" / profile
        result["control_log"] = str(home / "control.log")
        result["data_dir"] = str(args.data_dir)
        result["log_dir"] = str(args.data_dir / "logs")
        if not args.bundle.is_absolute() or not args.data_dir.is_absolute():
            raise Problem("invalid_arguments", "程序目录和上传数据目录必须是绝对路径")
        if args.no_worker:
            if args.action != "start":
                raise Problem("invalid_arguments", "--no-worker 仅支持与 start 动作配合使用")
            if profile == "MuMu":
                raise Problem(
                    "invalid_arguments",
                    "日常 MuMu 配置不支持 --no-worker；副本演练请指定独立的 --profile 与空闲 --api-url",
                )
        expected = args.expected_deployment
        if (expected is not None or args.action in ("stop", "rollback")) and not is_deployment_id(
            expected
        ):
            raise Problem("invalid_arguments", "请提供当前工作区绑定的有效部署编号")
        manager = Portable(args.bundle, home, api_url=args.api_url)
        result["profile"] = profile
        result["api_url"] = manager.api_url
        if args.action == "start":
            outcome = manager.start(
                data_dir=args.data_dir,
                expected_deployment=expected,
                worker=not args.no_worker,
            )
        else:
            dispatch = {
                "stop": manager.stop,
                "upgrade": manager.upgrade,
                "rollback": manager.rollback,
            }
            outcome = dispatch[args.action](data_dir=args.data_dir, expected_deployment=expected)
        warning = outcome.pop("warning", None)
        result.update(outcome)
        result.update(ok=True, message=MESSAGES[result["status"]])
        if warning:
            result["message"] += "。" + warning
        exit_code = 0
    except Problem as exc:
        result.update(code=exc.code, message=exc.message)
        if exc.details:
            result["conflict"] = exc.details
        diag = getattr(exc, "diagnostic", None)
        if diag:
            diagnostic = sanitize_text(str(diag), max_chars=1024)
        elif exc.__cause__ is not None:
            diagnostic = format_exception_summary(exc.__cause__, max_chars=512)
        exit_code = {
            "invalid_arguments": 2,
            "portable_binding": 3,
            "portable_port": 4,
            "portable_conflict": 4,
            "migration_active_worker": 4,
            "portable_busy": 5,
            "migration_busy": 5,
        }.get(exc.code, 1)
    except Exception as exc:
        result.update(
            code="portable_error", message="无法完成上传后台操作，请检查程序目录、运行记录和日志"
        )
        diagnostic = format_sanitized_traceback(exc, max_chars=4000)
        exit_code = 1
    finally:
        root_logger.removeHandler(collector)

    if diagnostic is None and collector.messages:
        diagnostic = sanitize_text("\n".join(collector.messages), max_chars=1024)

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
