"""Process and storage management for the Windows portable distribution."""

import argparse
from contextlib import closing, contextmanager
from dataclasses import replace
import json
import logging
import os
from pathlib import Path
import re
import socket
import sqlite3
import stat
import subprocess
import sys
from threading import Event, Lock, Thread
import time
from typing import NamedTuple
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener
from uuid import UUID, uuid4

from upload_platform.config import Config, validate_max_manifest_bytes
from upload_platform.domain.core import Problem
from upload_platform.infrastructure.database import SCHEMA_VERSION, Database
from upload_platform.infrastructure.diagnostics import (
    format_exception_summary,
    sanitize_text,
)
from upload_platform.infrastructure.engine_isolation import EngineBusy, EngineIsolation
from upload_platform.infrastructure.files import lexical_root
from upload_platform.infrastructure.migration import (
    V5_SCHEMA_VERSION,
    V6_SCHEMA_VERSION,
    V7_SCHEMA_VERSION,
    inspect_database,
    is_relocated_portable_state_root,
    read_migration_state,
    rollback_upgrade,
    upgrade_database,
)
from upload_platform.infrastructure.windows import process_creation

ADDRESS = "http://127.0.0.1:8765"
ROLES = ("server", "worker")
ENGINE = "bilibili-upload-engine.exe"
BAIDU_ENGINE = "baidu-upload-engine.exe"
GDRIVE_ENGINE = "gdrive-upload-engine.exe"
BUILD_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")
PROFILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
FILE_BUSY_ERRORS = {5, 32, 33}  # access denied, sharing violation, lock violation
FILE_RETRIES = 20
FILE_RETRY_DELAY = 0.25
INITIAL_CORE = ".upload-platform-initializing"
CHECK_IMAGE_TIMEOUT = 30
WAIT_READY_TIMEOUT = 60
DIAGNOSTICS_TIMEOUT = 5
logger = logging.getLogger(__name__)


def control_start_timeout_sec(engine_count: int) -> int:
    """按包内声明引擎数与后台角色数推导 portable_control start 的最坏启动预算（秒）。"""
    if type(engine_count) is not int or engine_count < 1:
        raise ValueError("engine_count must be a positive integer")
    return engine_count * CHECK_IMAGE_TIMEOUT + len(ROLES) * WAIT_READY_TIMEOUT


class StartedRole(NamedTuple):
    process: subprocess.Popen
    failure_path: Path


def fail(message):
    raise Problem("portable_startup", message)


def owner_conflict(message, record):
    data_dir = record.get("data", "")
    bundle = record.get("bundle", "")
    deployment_id = record.get("deployment_id", "")
    raise Problem(
        "portable_conflict",
        f"{message}\n当前数据目录：{data_dir}\n运行程序目录：{bundle}",
        details={
            "data_dir": data_dir,
            "bundle": bundle,
            "deployment_id": deployment_id,
            "api_url": record.get("api_url", ADDRESS),
        },
    )


def load_json(path):
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object")
    return value


def retry_file_access(path, action, operation):
    for attempt in range(FILE_RETRIES + 1):
        try:
            return operation(), attempt
        except OSError as exc:
            error = getattr(exc, "winerror", None)
            if error not in FILE_BUSY_ERRORS or attempt == FILE_RETRIES:
                raise Problem(
                    "portable_state_file",
                    f"{action}失败：{path}\n{exc}；已重试 {attempt} 次，原文件未替换",
                ) from exc
            time.sleep(FILE_RETRY_DELAY)


def read_record(path):
    import ctypes
    import pywintypes
    import win32con
    import win32file

    def snapshot():
        try:
            handle = win32file.CreateFile(
                str(path),
                win32con.GENERIC_READ,
                win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE | win32con.FILE_SHARE_DELETE,
                None,
                win32con.OPEN_EXISTING,
                0,
                None,
            )
            try:
                return win32file.ReadFile(handle, win32file.GetFileSize(handle))[1]
            finally:
                handle.Close()
        except pywintypes.error as exc:
            if exc.winerror in (2, 3):
                return None
            raise ctypes.WinError(exc.winerror) from exc

    with exclusive(path.with_suffix(".publish.lock"), wait=True):
        content, _ = retry_file_access(path, "读取进程记录", snapshot)
    if content is None:
        return None
    value = json.loads(content.decode("utf-8"))
    if not isinstance(value, dict):
        fail(f"后台进程记录无效\n{path}")
    return value


def publish_record(path, value):
    # Separate from the lifetime role lock: a live role's record must remain readable.
    with exclusive(path.with_suffix(".publish.lock"), wait=True):
        return save_json(path, value)


def save_json(path, value):
    temporary = path.with_name(f".{path.name}-{uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        _, retries = retry_file_access(path, "原子替换", lambda: os.replace(temporary, path))
        return retries
    except BaseException as failure:
        try:
            temporary.unlink(missing_ok=True)
        except OSError as cleanup:
            failure.add_note(f"无法清理本次临时文件 {temporary}: {cleanup}")
        raise


def within_either(first, second):
    return first.is_relative_to(second) or second.is_relative_to(first)


def check_initial_directory(data):
    if not data.exists():
        return
    if data.is_dir():
        sqlite_files = {
            "core.sqlite3",
            "core.sqlite3-journal",
            "core.sqlite3-wal",
            "core.sqlite3-shm",
        }
        for entry in data.iterdir():
            if entry.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                break
            if entry.name == "logs" and entry.is_dir() and not any(entry.iterdir()):
                continue  # Older launchers created an empty log directory before the database.
            if entry.name == INITIAL_CORE and entry.is_dir():
                files = list(entry.iterdir())
                if not files or (
                    (entry / "core.sqlite3").is_file()
                    and all(
                        p.name in sqlite_files
                        and not (p.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
                        and p.is_file()
                        for p in files
                    )
                ):
                    continue
            break
        else:
            return
    fail(f"上传目录已有内容，无法确认原部署\n{data}")


def stable_directory(value, *, exists):
    path = Path(lexical_root(str(value)))
    if path.resolve() != path or (exists and not path.is_dir()):
        fail(f"目录不存在或指向其他位置\n{path}")
    return path


def validate_profile(profile):
    if (
        not isinstance(profile, str)
        or not PROFILE_NAME.fullmatch(profile)
        or profile.endswith(".")
        or profile.split(".", 1)[0].upper() in WINDOWS_RESERVED_NAMES
    ):
        raise Problem(
            "invalid_arguments",
            "隔离配置名仅允许字母、数字及 . _ -，不能以点号结尾或使用 Windows 保留设备名（最长 40 位）",
        )
    return profile


def _verify_pe_x64_executable(executable: Path):
    import pywintypes
    import win32file

    st = executable.lstat()
    if (st.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT) or not executable.is_file():
        raise ValueError("Expected a regular Windows executable")
    # The CRT's open() loses the distinction between access denied and a sharing violation.
    try:
        handle = win32file.CreateFile(
            str(executable),
            win32file.GENERIC_READ,
            win32file.FILE_SHARE_READ | win32file.FILE_SHARE_WRITE | win32file.FILE_SHARE_DELETE,
            None,
            win32file.OPEN_EXISTING,
            0,
            None,
        )
        with closing(handle):
            header = win32file.ReadFile(handle, 64)[1]
            if len(header) != 64 or header[:2] != b"MZ":
                raise ValueError("Expected a Windows executable")
            win32file.SetFilePointer(handle, int.from_bytes(header[60:], "little"), 0)
            if win32file.ReadFile(handle, 6)[1] != b"PE\0\0\x64\x86":
                raise ValueError("Expected an x64 engine")
    except pywintypes.error as exc:
        if exc.winerror in (32, 33):
            raise EngineBusy(executable, "读取 EXE", exc.winerror) from exc
        raise OSError(str(exc)) from exc


def _decode_and_sanitize_stderr(raw: bytes | str | None, *, max_chars: int = 512) -> str:
    if not raw:
        return ""
    text = (
        raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
    )
    return sanitize_text(text, max_chars=max_chars, keep="tail")


def _engine_check_diagnostic(exc: BaseException) -> str:
    if isinstance(exc, subprocess.CalledProcessError):
        tail = _decode_and_sanitize_stderr(exc.stderr)
        return f"exit_code={exc.returncode}" + (f" stderr={tail}" if tail else "")
    return format_exception_summary(exc, max_chars=512)


def _raise_engine_check_problem(label: str, directory: Path, exc: BaseException):
    detail = _engine_check_diagnostic(exc)
    logger.warning("%s引擎能力校验失败: directory=%s detail=%s", label, directory, detail)
    raise Problem(
        "portable_engine",
        f"{label}引擎缺失、无法运行或能力不符\n{directory}",
        diagnostic=detail,
    ) from exc


def _check_image(executable, expected):
    _verify_pe_x64_executable(executable)
    try:
        completed = subprocess.run(
            [str(executable), "capabilities"],
            cwd=executable.parent,
            timeout=CHECK_IMAGE_TIMEOUT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired as exc:
        tail = _decode_and_sanitize_stderr(exc.stderr)
        logger.warning(
            "引擎能力检查超时: executable=%s timeout=%ss stderr_tail=%s",
            executable.name,
            CHECK_IMAGE_TIMEOUT,
            tail or "<empty>",
        )
        raise EngineBusy(
            executable,
            "capabilities 超时",
            258,
            diagnostic=f"capabilities timeout ({CHECK_IMAGE_TIMEOUT}s)"
            + (f" stderr={tail}" if tail else ""),
        ) from exc
    except OSError as exc:
        if getattr(exc, "winerror", None) in (32, 33) and exc.filename in (None, str(executable)):
            logger.warning(
                "引擎能力检查遇到文件占用: executable=%s winerror=%s",
                executable.name,
                exc.winerror,
            )
            raise EngineBusy(executable, "启动 capabilities", exc.winerror) from exc
        raise
    if completed.returncode != 0:
        tail = _decode_and_sanitize_stderr(completed.stderr)
        logger.warning(
            "引擎能力检查退出异常: executable=%s exit_code=%s stderr_tail=%s",
            executable.name,
            completed.returncode,
            tail or "<empty>",
        )
        raise subprocess.CalledProcessError(
            completed.returncode,
            completed.args,
            output=completed.stdout,
            stderr=tail,
        )
    if json.dumps(json.loads(completed.stdout), sort_keys=True) != json.dumps(
        expected, sort_keys=True
    ):
        raise ValueError("Unexpected engine capabilities")
    return expected


def engine_capabilities(directory, build_id):
    if not BUILD_ID.fullmatch(build_id) or build_id.lower().endswith("-fixture"):
        fail("便携版需要正式 B 站引擎构建号")
    try:
        actual = load_json(directory / "capabilities.json")
        if (
            not isinstance(actual, dict)
            or actual.get("engine_build_id") != build_id
            or type(actual.get("protocol_version")) is not int
            or actual["protocol_version"] != 1
            or actual.get("platform_verification") != "verified"
            or actual.get("submit_api") != "web"
            or actual.get("upload_ready") is not True
            or actual.get("supports_self_only") is not True
            or not {"login", "upload", "query"}.issubset(actual["commands"])
            or actual["login_interaction"]
            != {
                "version": 1,
                "modes": ["terminal", "machine"],
                "image_type": "image/png",
            }
            or actual["metadata_limits"]["part_count"] < 3
        ):
            raise ValueError("Incompatible capability output")
        return _check_image(directory / ENGINE, actual)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        _raise_engine_check_problem("B 站", directory, exc)


def baidu_engine_capabilities(directory, build_id):
    if not BUILD_ID.fullmatch(build_id) or build_id.lower().endswith("-fixture"):
        fail("便携版需要正式百度网盘引擎构建号")
    try:
        actual = load_json(directory / "capabilities.json")
        login_interaction = actual.get("login_interaction") if isinstance(actual, dict) else None
        if (
            not isinstance(actual, dict)
            or actual.get("engine_build_id") != build_id
            or type(actual.get("protocol_version")) is not int
            or actual["protocol_version"] != 1
            or actual.get("fixture_mode") is not False
            or actual.get("supervised_exec") is not True
            or type(actual.get("chunk_concurrency")) is not int
            or actual["chunk_concurrency"] != 1
            or actual.get("implemented_conflict_fail") is not True
            or actual.get("implemented_zero_byte") is not True
            or actual.get("implemented_empty_dir") is not True
            or not isinstance(actual.get("auth_routes"), list)
            or "qr" not in actual["auth_routes"]
            or not isinstance(login_interaction, dict)
            or type(login_interaction.get("version")) is not int
            or login_interaction["version"] != 1
            or not isinstance(login_interaction.get("modes"), list)
            or "machine" not in login_interaction["modes"]
            or login_interaction.get("image_type") != "image/png"
        ):
            raise ValueError("Incompatible baidu capability output")
        return _check_image(directory / BAIDU_ENGINE, actual)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        _raise_engine_check_problem("百度网盘", directory, exc)


def gdrive_engine_capabilities(directory, build_id):
    if not BUILD_ID.fullmatch(build_id) or build_id.lower().endswith("-fixture"):
        fail("便携版需要正式 Google Drive 引擎构建号")
    try:
        actual = load_json(directory / "capabilities.json")
        login_interaction = actual.get("login_interaction") if isinstance(actual, dict) else None
        if (
            not isinstance(actual, dict)
            or actual.get("engine_build_id") != build_id
            or type(actual.get("protocol_version")) is not int
            or actual["protocol_version"] != 1
            or actual.get("fixture_mode") is not False
            or actual.get("supervised_exec") is not True
            or type(actual.get("chunk_concurrency")) is not int
            or actual["chunk_concurrency"] != 1
            or actual.get("implemented_conflict_fail") is not True
            or actual.get("implemented_zero_byte") is not True
            or actual.get("implemented_empty_dir") is not True
            or not isinstance(actual.get("auth_routes"), list)
            or "oauth_pkce" not in actual["auth_routes"]
            or not isinstance(login_interaction, dict)
            or type(login_interaction.get("version")) is not int
            or login_interaction["version"] != 1
            or not isinstance(login_interaction.get("modes"), list)
            or "browser_oauth" not in login_interaction["modes"]
            or login_interaction.get("challenge_kind") != "oauth_url"
        ):
            raise ValueError("Incompatible gdrive capability output")
        return _check_image(directory / GDRIVE_ENGINE, actual)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        _raise_engine_check_problem("Google Drive ", directory, exc)


@contextmanager
def exclusive(path, *, wait=False):
    import msvcrt

    with path.open("a+b") as stream:
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise Problem("portable_busy", "正在启动或退出，请稍后再查看") from exc
        try:
            yield
        finally:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def live_process(record):
    import pywintypes
    import win32api
    import win32event
    import win32process

    pid = record.get("pid")
    creation_time = record.get("creation_time")
    bundle = record.get("bundle")
    if (
        type(pid) is not int
        or pid <= 0
        or not isinstance(creation_time, str)
        or not creation_time
        or not isinstance(bundle, str)
        or not bundle
    ):
        fail("后台进程记录缺少必要字段")
    try:
        process = win32api.OpenProcess(0x00100000 | 0x1000, False, pid)
    except pywintypes.error as exc:
        if exc.winerror in (87, 1168):
            return False
        raise Problem("portable_process", "无法核验后台进程身份，请检查运行权限") from exc
    try:
        alive = (
            win32event.WaitForSingleObject(process, 0) == win32event.WAIT_TIMEOUT
            and process_creation(process) == creation_time
        )
        if (
            alive
            and Path(win32process.GetModuleFileNameEx(process, 0))
            != Path(bundle) / "runtime/python.exe"
        ):
            raise Problem("portable_process", "后台进程与记录的程序目录不符，请核对运行记录")
        return alive
    except pywintypes.error as exc:
        # The role can finish exiting between the zero-time wait and the image query.
        if win32event.WaitForSingleObject(process, 250) == win32event.WAIT_OBJECT_0:
            return False
        raise Problem("portable_process", "无法核验后台进程身份，请检查运行权限") from exc
    finally:
        process.Close()


class Portable:
    def __init__(self, bundle, home, *, api_url=ADDRESS):
        from urllib.parse import urlsplit

        self.bundle = bundle.resolve(strict=True)
        self.home = stable_directory(home, exists=False)
        try:
            if not isinstance(api_url, str):
                raise ValueError("Expected string URL")
            parsed = urlsplit(api_url)
            port = parsed.port
        except ValueError as exc:
            raise Problem(
                "invalid_arguments", f"便携服务地址必须为 http://127.0.0.1:<端口>\n{api_url}"
            ) from exc
        if (
            parsed.scheme != "http"
            or parsed.hostname != "127.0.0.1"
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path not in ("", "/")
            or type(port) is not int
            or not (1 <= port <= 65535)
        ):
            raise Problem(
                "invalid_arguments", f"便携服务地址必须为 http://127.0.0.1:<端口>\n{api_url}"
            )
        self.api_url = f"http://127.0.0.1:{port}"
        self.api_port = port
        self.opener = build_opener(ProxyHandler({}))

    @classmethod
    def for_profile(cls, bundle, profile="MuMu", *, api_url=ADDRESS):
        name = validate_profile(profile)
        return cls(
            bundle,
            Path(os.environ["LOCALAPPDATA"]) / "fileUploadPlatform" / name,
            api_url=api_url,
        )

    @classmethod
    def for_user(cls, bundle):
        return cls.for_profile(bundle, "MuMu")

    def data_directory(self, value):
        data = stable_directory(value, exists=False)
        if within_either(data, self.bundle) or within_either(data, self.home):
            fail(f"程序、启动设置和私有数据须使用分开的目录\n{data}")
        stable_directory(data / "core", exists=False)
        stable_directory(data / "bilibili-private", exists=False)
        stable_directory(data / "baidu-private", exists=False)
        stable_directory(data / "gdrive-private", exists=False)
        stable_directory(data / "logs", exists=False)
        return data

    def bundle_declarations(self):
        try:
            manifest = load_json(self.bundle / "release.json")
            release = manifest["release"]
            if not isinstance(release, str) or not release.strip():
                raise ValueError("Missing release")
            bili_build_id = manifest.get("engine_build_id")
            if bili_build_id is not None and (
                not isinstance(bili_build_id, str)
                or not BUILD_ID.fullmatch(bili_build_id)
                or bili_build_id.endswith(".")
            ):
                raise ValueError("Invalid engine_build_id")
            baidu_build_id = manifest.get("baidu_engine_build_id")
            if baidu_build_id is not None and (
                not isinstance(baidu_build_id, str)
                or not BUILD_ID.fullmatch(baidu_build_id)
                or baidu_build_id.endswith(".")
            ):
                raise ValueError("Invalid baidu_engine_build_id")
            gdrive_build_id = manifest.get("gdrive_engine_build_id")
            if gdrive_build_id is not None and (
                not isinstance(gdrive_build_id, str)
                or not BUILD_ID.fullmatch(gdrive_build_id)
                or gdrive_build_id.endswith(".")
            ):
                raise ValueError("Invalid gdrive_engine_build_id")
            present_ids = [
                bid.lower()
                for bid in (bili_build_id, baidu_build_id, gdrive_build_id)
                if bid is not None
            ]
            if not present_ids:
                raise ValueError("No engines declared")
            if len(present_ids) != len(set(present_ids)):
                raise ValueError("Duplicate engine build IDs")
            max_manifest_bytes = None
            if "max_manifest_bytes" in manifest:
                max_manifest_bytes = validate_max_manifest_bytes(manifest["max_manifest_bytes"])
            declared_start_timeout = None
            if "control_start_timeout_sec" in manifest:
                raw_timeout = manifest["control_start_timeout_sec"]
                if type(raw_timeout) is not int or raw_timeout <= 0:
                    raise ValueError("Invalid control_start_timeout_sec")
                declared_start_timeout = raw_timeout
        except (OSError, ValueError, KeyError, Problem) as exc:
            raise Problem("portable_release", "便携包版本清单缺失或损坏，请完整解压") from exc
        bilibili = (
            (bili_build_id, self.bundle / "engines" / bili_build_id)
            if bili_build_id is not None
            else None
        )
        baidu = (
            (baidu_build_id, self.bundle / "engines" / baidu_build_id)
            if baidu_build_id is not None
            else None
        )
        gdrive = (
            (gdrive_build_id, self.bundle / "engines" / gdrive_build_id)
            if gdrive_build_id is not None
            else None
        )
        return {
            "release": release,
            "bilibili": bilibili,
            "baidu": baidu,
            "gdrive": gdrive,
            "max_manifest_bytes": max_manifest_bytes,
            "control_start_timeout_sec": declared_start_timeout,
        }

    @staticmethod
    def check_engine(info, platform):
        build, directory = info[platform]
        check = {
            "bilibili": engine_capabilities,
            "baidu": baidu_engine_capabilities,
            "gdrive": gdrive_engine_capabilities,
        }[platform]
        check(directory, build)

    def bundle_engines(self):
        info = self.bundle_declarations()
        for platform in ("bilibili", "baidu", "gdrive"):
            if info[platform]:
                self.check_engine(info, platform)
        return info

    def bundle_engine(self):
        info = self.bundle_engines()
        if info["bilibili"] is None:
            raise Problem("portable_release", "便携包版本清单缺少 B 站引擎声明，请完整解压")
        build_id, engine = info["bilibili"]
        return build_id, engine, info["release"]

    def _preserved_engine_state_root(
        self, config_path: Path, default_root: Path, forbidden: list[Path]
    ) -> tuple[Path, dict]:
        existing: dict = {}
        if config_path.is_file():
            try:
                loaded = load_json(config_path)
                existing = loaded
            except (OSError, ValueError):
                existing = {}
        raw_root = existing.get("state_root")
        if isinstance(raw_root, str) and raw_root.strip():
            try:
                candidate = stable_directory(raw_root, exists=True)
                if (
                    candidate.parent != candidate
                    and not is_relocated_portable_state_root(candidate, default_root)
                    and not any(within_either(candidate, other) for other in forbidden)
                ):
                    return candidate, existing
            except Problem:
                pass
        default_root.mkdir(parents=True, exist_ok=True)
        return default_root, existing

    def _write_engine_configs(self, data, bundle_info):
        (data / "logs").mkdir(parents=True, exist_ok=True)
        core_dir = (data / "core").resolve() if (data / "core").exists() else (data / "core")
        if bundle_info["bilibili"] is not None:
            from upload_platform.adapters.bilibili.config import EngineConfig

            bili_id, bili_dir = bundle_info["bilibili"]
            bili_cfg_path = data / "engine.json"
            bili_root, prev = self._preserved_engine_state_root(
                bili_cfg_path,
                data / "bilibili-private",
                [core_dir, data / "baidu-private", data / "gdrive-private"],
            )
            payload = {
                "executable": str(bili_dir / ENGINE),
                "build_id": bili_id,
                "capabilities_file": str(bili_dir / "capabilities.json"),
                "state_root": str(bili_root),
                "allow_self_only": (
                    prev["allow_self_only"] if type(prev.get("allow_self_only")) is bool else True
                ),
            }
            if type(prev.get("allow_hide_in_space")) is bool:
                payload["allow_hide_in_space"] = prev["allow_hide_in_space"]
            save_json(bili_cfg_path, payload)
            EngineConfig.load(bili_cfg_path)
        if bundle_info["baidu"] is not None:
            from upload_platform.adapters.baidu.config import BaiduEngineConfig

            baidu_id, baidu_dir = bundle_info["baidu"]
            baidu_cfg_path = data / "baidu-engine.json"
            baidu_root, _ = self._preserved_engine_state_root(
                baidu_cfg_path,
                data / "baidu-private",
                [core_dir, data / "bilibili-private", data / "gdrive-private"],
            )
            save_json(
                baidu_cfg_path,
                {
                    "executable": str(baidu_dir / BAIDU_ENGINE),
                    "build_id": baidu_id,
                    "capabilities_file": str(baidu_dir / "capabilities.json"),
                    "state_root": str(baidu_root),
                },
            )
            BaiduEngineConfig.load(baidu_cfg_path)
        if bundle_info.get("gdrive") is not None:
            from upload_platform.adapters.gdrive.config import GDriveEngineConfig

            gdrive_id, gdrive_dir = bundle_info["gdrive"]
            gdrive_cfg_path = data / "gdrive-engine.json"
            gdrive_root, prev_gd = self._preserved_engine_state_root(
                gdrive_cfg_path,
                data / "gdrive-private",
                [core_dir, data / "bilibili-private", data / "baidu-private"],
            )
            prev_oauth = prev_gd.get("oauth_client_file")
            oauth_path = (
                prev_oauth
                if isinstance(prev_oauth, str) and prev_oauth.strip()
                else str(gdrive_root / "oauth_client.json")
            )
            gd_payload = {
                "executable": str(gdrive_dir / GDRIVE_ENGINE),
                "build_id": gdrive_id,
                "capabilities_file": str(gdrive_dir / "capabilities.json"),
                "state_root": str(gdrive_root),
                "oauth_client_file": oauth_path,
            }
            if isinstance(prev_gd.get("proxy_url"), str) and prev_gd["proxy_url"].strip():
                gd_payload["proxy_url"] = prev_gd["proxy_url"].strip()
            save_json(gdrive_cfg_path, gd_payload)
            GDriveEngineConfig.load(gdrive_cfg_path)

    @staticmethod
    def _runtime_config_path(data: Path) -> Path:
        return data / "runtime-config.json"

    def _write_runtime_config(self, data: Path, bundle_info: dict) -> Path:
        payload: dict = {
            "data_dir": str(data / "core"),
            "api_url": self.api_url,
            "dashboard_dir": str(self.bundle / "dashboard"),
        }
        if bundle_info["bilibili"] is not None:
            payload["bilibili_config"] = str(data / "engine.json")
        if bundle_info["baidu"] is not None:
            payload["baidu_config"] = str(data / "baidu-engine.json")
        if bundle_info.get("gdrive") is not None:
            payload["gdrive_config"] = str(data / "gdrive-engine.json")
        if bundle_info["max_manifest_bytes"] is not None:
            payload["max_manifest_bytes"] = bundle_info["max_manifest_bytes"]
        cfg_path = self._runtime_config_path(data)
        save_json(cfg_path, payload)
        Config.from_file(cfg_path)
        return cfg_path

    @contextmanager
    def operation(self):
        self.home.mkdir(parents=True, exist_ok=True)
        with exclusive(self.home / "launcher.lock"):
            yield

    def record_path(self, role):
        return self.home / f"{role}.json"

    def record(self, role, deployment, data=None):
        path = self.record_path(role)
        value = read_record(path)
        if value is not None and (type(value.get("pid")) is not int or value["pid"] <= 0):
            fail(f"后台进程记录无效\n{path}")
        if value is None or not live_process(value):
            return None
        token = value.get("token")
        rec_data = value.get("data")
        if (
            value.get("role") != role
            or not isinstance(token, str)
            or not re.fullmatch(r"[0-9a-f]{32}", token)
            or not isinstance(rec_data, str)
            or not rec_data
        ):
            fail(f"后台进程记录无效\n{path}")
        if deployment != value.get("deployment_id") or (
            data is not None and Path(rec_data) != data
        ):
            owner_conflict(f"后台 {role} 正在使用其他部署", value)
        recorded_url = value.get("api_url", ADDRESS)
        if recorded_url != self.api_url:
            owner_conflict(f"后台 {role} 正在使用其他服务地址（{recorded_url}）", value)
        return value

    def marker(self, token):
        return self.home / f"{token}.stop"

    def diagnostics(self, route):
        with self.opener.open(
            self.api_url + "/api/v1/" + route, timeout=DIAGNOSTICS_TIMEOUT
        ) as response:
            return json.load(response)

    def health(self, deployment):
        try:
            value = self.diagnostics("system/health")
        except (URLError, OSError, ValueError):
            return None
        if value.get("deployment_id") != deployment:
            fail(f"本机 {self.api_port} 端口由其他部署使用")
        return value if value.get("api") == value.get("database") == "ready" else None

    def wait(self, status, child, label):
        deadline = time.monotonic() + WAIT_READY_TIMEOUT
        while time.monotonic() < deadline:
            result = status()
            if result:
                return result
            if child is not None and child.process.poll() is not None:
                # Only this launch knows the token. A previous role's diagnostic cannot match.
                failure = child.failure_path
                if failure.is_file():
                    detail = load_json(failure)
                    raise Problem(detail["code"], detail["message"])
                break
            time.sleep(0.2)
        fail(f"{label}未就绪，请查看对应日志")

    def spawn(self, role, deployment, data, env, owned, *, config_path, engine_instance=None):
        token = uuid4().hex
        log_path = data / "logs" / f"{role}.log"
        command = [
            str(self.bundle / "runtime/python.exe"),
            "-B",
            "-X",
            "utf8",
            "-m",
            "upload_platform.portable",
            "--bundle",
            str(self.bundle),
            "--home",
            str(self.home),
            "--role",
            role,
            "--deployment",
            deployment,
            "--token",
            token,
            "--api-url",
            self.api_url,
            "--config",
            str(config_path),
        ]
        if engine_instance:
            command += ["--engine-instance", engine_instance]
        try:
            with log_path.open("ab") as log:
                process = subprocess.Popen(
                    command,
                    cwd=self.bundle,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
        except OSError as exc:
            raise Problem("portable_process", f"无法启动 {role}\n日志位置 {log_path}") from exc
        owned.append((process, token))
        return StartedRole(process, startup_error_path(data, role, token))

    @staticmethod
    def _builds(info):
        return {p: info[p][0] for p in ("bilibili", "baidu", "gdrive") if info.get(p)}

    def _isolation(self, info, instance, worker_present=None):
        return EngineIsolation(
            instance,
            self._builds(info),
            lambda p: self.check_engine(info, p),
            worker_present=worker_present,
        )

    @staticmethod
    def _check_platforms(info, platforms, isolation):
        for name, label, required in (
            ("bilibili", "B 站", ("multipart", "self_only")),
            ("baidu", "百度网盘", ("file_set", "empty_dir", "zero_byte", "conflict_fail")),
            ("gdrive", " Google Drive ", ("file_set", "empty_dir", "zero_byte", "conflict_fail")),
        ):
            if not info.get(name):
                continue
            entry = platforms.get(name) or {}
            capabilities = entry.get("capabilities", {})
            waiting = isolation is not None and isolation.reason(name) == "engine_unavailable"
            oauth_blocked = (
                name == "gdrive"
                and not waiting
                and entry.get("reason") in ("oauth_client_not_configured", "oauth_client_invalid")
            )
            enabled = not waiting and not oauth_blocked
            remote = ("login", "remote_query")
            if name in ("baidu", "gdrive"):
                remote += ("remote_directory_browse",)
            if (
                not entry.get("configured")
                or entry.get("engine_build") != info[name][0]
                or not all(capabilities.get(key) for key in required)
                or entry.get("enabled") is not enabled
                or (
                    waiting
                    and (
                        entry.get("reason") != "engine_unavailable"
                        or capabilities.get("login_reason") != "engine_unavailable"
                    )
                )
                or any(capabilities.get(key) is not enabled for key in remote)
            ):
                fail(f"API 报告的{label}引擎构建或能力不符")

    def start(self, *, data_dir, expected_deployment=None, worker=True):
        with self.operation():
            data = self.data_directory(data_dir)
            db_file = data / "core/core.sqlite3"
            expected = expected_deployment
            if (data / "core-v2").exists():
                fail(f"此目录属于旧上传部署，请使用原上传程序打开\n{data / 'core-v2'}")
            mig_state = read_migration_state(data / "core")
            if mig_state is not None and mig_state.get("stage") not in ("completed", "rolled_back"):
                raise Problem(
                    "migration_incomplete",
                    "检测到未收尾的数据库升级，请先执行 upgrade 收尾或 rollback 回退，当前禁止启动后台",
                    503,
                )
            if expected is not None or db_file.exists():
                deployment = existing_deployment(db_file)
                if expected is not None and expected != deployment:
                    raise Problem("portable_binding", f"原数据库的部署编号不符\n{db_file}")
            else:
                check_initial_directory(data)
                deployment = None
            server = self.record("server", deployment, data)
            worker_record = self.record("worker", deployment, data)
            if not worker and worker_record is not None:
                owner_conflict(
                    "此配置已有运行中的 Worker，副本演练模式（--no-worker）禁止在有 Worker 运行时启动",
                    worker_record,
                )
            bundle_info = self.bundle_declarations()
            release = bundle_info["release"]
            builds = self._builds(bundle_info)
            for record in (server, worker_record):
                if record and (
                    Path(record["bundle"]) != self.bundle
                    or record.get("release") != release
                    or record.get("engine_builds", None if len(builds) >= 2 else builds) != builds
                ):
                    owner_conflict(
                        "后台来自其他解压目录或旧版本，请先用原工作区绑定正常退出", record
                    )
                if record and self.marker(record["token"]).exists():
                    fail("上传平台正在退出，请稍后再启动")
            if server is None:
                check_port(self.api_port)
            isolation = None
            if len(builds) >= 2:
                survivor = server or worker_record
                instance = survivor.get("engine_instance") if survivor else uuid4().hex
                if not isinstance(instance, str) or not re.fullmatch(r"[a-f0-9]{32}", instance):
                    fail("存活后台缺少有效的引擎实例记录")
                isolation = self._isolation(bundle_info, instance)
                for record in (server, worker_record):
                    if record and record.get("engine_instance") != instance:
                        owner_conflict("后台使用的引擎构建或实例不符", record)
            for platform in builds:
                if isolation:
                    isolation.probe(platform, startup=True)
                else:
                    self.check_engine(bundle_info, platform)
            if isolation and len(isolation.paused()) >= (len(builds) if worker else 1):
                raise Problem("portable_engine", isolation.warning())
            if deployment is None:
                staged = data / INITIAL_CORE
                database = Database(Config(staged, api_url=self.api_url))
                try:
                    deployment = database.initialize()
                finally:
                    database.close()
                # On Windows rename publishes the complete database without replacing an existing core.
                staged.rename(db_file.parent)
            (data / "logs").mkdir(parents=True, exist_ok=True)
            runtime_config_path = self._runtime_config_path(data)
            if server is None and worker_record is None:
                self._write_engine_configs(data, bundle_info)
                runtime_config_path = self._write_runtime_config(data, bundle_info)
            elif (server is None or (worker and worker_record is None)) and (
                not runtime_config_path.is_file()
            ):
                runtime_config_path = self._write_runtime_config(data, bundle_info)
            env = process_env()
            engine_instance = isolation.instance if isolation else None
            before = activity_count(db_file)
            owned = []
            try:
                server_process = None
                if server is None:
                    server_process = self.spawn(
                        "server",
                        deployment,
                        data,
                        env,
                        owned,
                        config_path=runtime_config_path,
                        engine_instance=engine_instance,
                    )

                def server_ready():
                    role = self.record("server", deployment, data)
                    if not role or (server_process and role["pid"] != server_process.process.pid):
                        return None
                    return self.health(deployment)

                self.wait(server_ready, server_process, "API 或数据库")

                def platform_report():
                    return {entry["id"]: entry for entry in self.diagnostics("platforms")["items"]}

                paused = isolation and isolation.paused()
                platforms = platform_report()
                if isolation and paused != isolation.paused():
                    # A background probe or a live request changed state during the API read.
                    platforms = platform_report()
                self._check_platforms(bundle_info, platforms, isolation if worker else None)
                if worker:
                    worker_process = None
                    if worker_record is None:
                        worker_process = self.spawn(
                            "worker",
                            deployment,
                            data,
                            env,
                            owned,
                            config_path=runtime_config_path,
                            engine_instance=engine_instance,
                        )

                    def worker_ready():
                        role = self.record("worker", deployment, data)
                        health = self.health(deployment)
                        return (
                            role
                            and health
                            and any(
                                row["pid"] == role["pid"]
                                and row["id"] == role["worker_id"]
                                and row["active"]
                                for row in health["workers"]
                            )
                        )

                    self.wait(worker_ready, worker_process, "Worker 心跳")
                    if isolation and len(isolation.paused()) >= len(builds):
                        raise Problem("portable_engine", isolation.warning())
            except Exception:
                if owned and activity_count(db_file) == before:
                    for process, token in reversed(owned):
                        if process.poll() is None:
                            self.marker(token).touch()
                            try:
                                process.wait(timeout=8)
                            except subprocess.TimeoutExpired:
                                break  # Leave any draining process and its dependency running.
                raise
            if worker:
                started = [
                    role
                    for role, previous in zip(ROLES, (server, worker_record))
                    if previous is None
                ]
                status = "started" if len(started) == 2 else "repaired" if started else "reused"
                return {
                    "status": status,
                    "deployment_id": deployment,
                    "started_roles": started,
                    "worker_enabled": True,
                    **(
                        {"warning": isolation.warning()} if isolation and isolation.paused() else {}
                    ),
                }
            started = ["server"] if server is None else []
            status = "started" if started else "reused"
            return {
                "status": status,
                "deployment_id": deployment,
                "started_roles": started,
                "worker_enabled": False,
            }

    def _ensure_stopped(self, *, deployment=None, data=None):
        for role in ("worker", "server"):
            path = self.record_path(role)
            value = read_record(path)
            if value is not None:
                if type(value.get("pid")) is not int or value["pid"] <= 0:
                    fail(f"后台进程记录无效\n{path}")
                if live_process(value):
                    if (
                        deployment is not None
                        and value.get("deployment_id") == deployment
                        and (data is None or Path(value.get("data", "")) == data)
                    ):
                        raise Problem(
                            "migration_active_worker",
                            f"检测到本部署的后台 {role}（pid={value['pid']}）仍在运行，请先执行 stop 退出后再操作",
                            409,
                        )
                    owner_conflict(f"后台 {role} 正在使用其他部署，请先停止对应实例", value)
            lock = self.home / f"{role}.lock"
            if lock.exists():
                with exclusive(lock):
                    pass
        check_port(self.api_port)

    def upgrade(self, *, data_dir, expected_deployment=None):
        with self.operation():
            data = self.data_directory(data_dir)
            if (data / "core-v2").exists():
                fail(f"此目录属于旧上传部署，请使用原上传程序打开\n{data / 'core-v2'}")
            db_file = data / "core/core.sqlite3"
            bundle_info = self.bundle_engines()
            mig_state = read_migration_state(data / "core")
            info = inspect_database(db_file)
            if expected_deployment is not None:
                if mig_state is not None and mig_state.get("deployment_id") not in (
                    None,
                    expected_deployment,
                ):
                    raise Problem("portable_binding", f"升级状态中的部署编号不符\n{db_file}")
                if (
                    info["deployment_id"] is not None
                    and info["deployment_id"] != expected_deployment
                ):
                    raise Problem("portable_binding", f"原数据库的部署编号不符\n{db_file}")
            if info["status"] == "empty":
                raise Problem("portable_database", f"原数据库丢失或为空\n{db_file}")
            self._ensure_stopped(
                deployment=expected_deployment or info.get("deployment_id"), data=data
            )
            cfg = Config(data / "core", api_url=self.api_url)
            result = upgrade_database(
                cfg,
                companion_finalizer=lambda: self._write_engine_configs(data, bundle_info),
            )
            if existing_deployment(db_file) != result["deployment_id"]:
                raise Problem("migration_failed", f"升级后部署编号复核失败\n{db_file}", 503)
            return result

    def rollback(self, *, data_dir, expected_deployment):
        with self.operation():
            data = self.data_directory(data_dir)
            if not (data / "core" / "migration-state.json").is_file():
                raise Problem("rollback_unavailable", "未找到升级状态记录，无法自动回退", 409)
            self._ensure_stopped(deployment=expected_deployment, data=data)
            cfg = Config(data / "core", api_url=self.api_url)
            return rollback_upgrade(cfg, expected_deployment=expected_deployment)

    def stop(self, *, data_dir, expected_deployment):
        with self.operation():
            data = self.data_directory(data_dir)
            if existing_deployment(data / "core/core.sqlite3") != expected_deployment:
                raise Problem("portable_binding", f"原数据库的部署编号不符\n{data}")
            worker, server = (
                self.record(role, expected_deployment, data) for role in ("worker", "server")
            )
            for role, record in (("worker", worker), ("server", server)):
                lock = self.home / f"{role}.lock"
                if record is None and lock.exists():
                    # A role holding the lock without a verifiable record must not be
                    # treated as stopped, nor may its dependency be shut down.
                    with exclusive(lock):
                        pass
            if server is None:
                check_port(self.api_port)
            for record in (worker, server):
                if record:
                    self.marker(record["token"]).touch()
                    while live_process(record):
                        time.sleep(0.25)
            return {
                "status": "stopped" if worker or server else "already_stopped",
                "deployment_id": expected_deployment,
            }


def check_port(port=8765):
    try:
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            probe.bind(("127.0.0.1", port))
    except OSError as exc:
        raise Problem("portable_port", f"本机 {port} 端口已被占用，请检查正在运行的程序") from exc


def is_deployment_id(value):
    try:
        identifier = UUID(value)
        return identifier.version == 4 and str(identifier) == value
    except (ValueError, TypeError, AttributeError):
        return False


def existing_deployment(file):
    try:
        if not file.is_file() or not file.stat().st_size:
            fail(f"原数据库丢失或为空\n{file}")
        with closing(sqlite3.connect(file.as_uri() + "?mode=ro", uri=True)) as conn:
            row = conn.execute(
                "SELECT version, deployment_id FROM schema_version WHERE id='core'"
            ).fetchone()
            if row is not None and row[0] == V5_SCHEMA_VERSION and is_deployment_id(row[1]):
                raise Problem(
                    "portable_database",
                    f"检测到 0.2.0（格式 v5）数据库，请先执行 upgrade 一步升级后再启动\n{file}",
                )
            if row is not None and row[0] == V6_SCHEMA_VERSION and is_deployment_id(row[1]):
                raise Problem(
                    "portable_database",
                    f"检测到旧版（格式 v6）数据库，请先执行 upgrade 一步升级后再启动\n{file}",
                )
            if row is not None and row[0] == V7_SCHEMA_VERSION and is_deployment_id(row[1]):
                raise Problem(
                    "portable_database",
                    f"检测到旧版（格式 v7）数据库，请先执行 upgrade 一步升级后再启动\n{file}",
                )
            if row is None or row[0] != SCHEMA_VERSION or not is_deployment_id(row[1]):
                raise ValueError("Unsupported database")
            return row[1]
    except Problem:
        raise
    except (sqlite3.DatabaseError, ValueError) as exc:
        raise Problem("portable_database", f"原数据库格式不受支持，请保留原库\n{file}") from exc


def activity_count(file):
    with closing(sqlite3.connect(file.as_uri() + "?mode=ro", uri=True)) as conn:
        return tuple(
            conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in (
                "tasks",
                "attempts",
                "directory_operations",
                "directory_attempts",
                "account_maintenance",
                "remote_queries",
            )
        )


def process_env():
    """仅剥离宿主机可能干扰便携运行时的环境变量，绝不写入任何平台业务环境变量。"""
    return {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(
            ("UPLOAD_PLATFORM_", "BUE_", "BDU_", "BAIDU_", "GDU_", "GDRIVE_", "PYTHON")
        )
    }


def startup_error_path(data, role, token):
    return data / "logs" / f"{role}-{token}.startup-error.json"


def serve(portable, role, deployment, token, *, config_path, engine_instance=None):
    import win32api

    from upload_platform.execution.runtime import Worker

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    config = Config.from_file(config_path)
    if config.api_url != portable.api_url:
        fail("后台运行配置中的服务地址与启动参数不一致")
    if existing_deployment(config.database) != deployment:
        fail(f"原数据库的部署编号不符\n{config.database}")
    flag = Event()
    with exclusive(portable.home / f"{role}.lock"):
        info = portable.bundle_declarations()
        record = {
            "role": role,
            "pid": os.getpid(),
            "bundle": str(portable.bundle),
            "release": info["release"],
            "engine_builds": portable._builds(info),
            "data": str(config.database.parent.parent),
            "api_url": portable.api_url,
            "creation_time": process_creation(win32api.GetCurrentProcess()),
            "deployment_id": deployment,
            "token": token,
        }
        instance = engine_instance
        if instance:
            for platform, image in (
                ("bilibili", ENGINE),
                ("baidu", BAIDU_ENGINE),
                ("gdrive", GDRIVE_ENGINE),
            ):
                if not info.get(platform):
                    continue
                engine = getattr(config, platform)
                build, directory = info[platform]
                if (
                    engine is None
                    or engine.build_id != build
                    or engine.executable != directory / image
                    or engine.capabilities_file != directory / "capabilities.json"
                ):
                    fail("后台引擎配置与发行包不符")

            def worker_present():
                return portable.record("worker", deployment, config.data_dir.parent) is not None

            isolation = portable._isolation(
                info, instance, worker_present if role == "server" else None
            )
            config = replace(config, isolation=isolation)
            record["engine_instance"] = instance
        database = Database(config)
        try:
            if role == "worker":
                worker = Worker(database, stop=flag)
                record["worker_id"] = worker.store.worker_id
            else:
                worker = None
            path = portable.record_path(role)
            try:
                retries = publish_record(path, record)
            except Problem as exc:
                # The controller reads this one-shot diagnostic only after this child exits.
                with startup_error_path(config.data_dir.parent, role, token).open(
                    "x", encoding="utf-8"
                ) as report:
                    json.dump(
                        {"code": exc.code, "message": exc.message}, report, ensure_ascii=False
                    )
                raise
            if retries:
                print(f"原子替换成功：{path}；已重试 {retries} 次", flush=True)

            def stop_requested():
                marker = portable.marker(token)
                while not flag.wait(0.25):
                    if marker.exists():
                        flag.set()
                    elif worker is not None and config.isolation:
                        config.isolation.poll()

            Thread(target=stop_requested, daemon=True).start()
            if not portable.marker(token).exists():
                if worker is not None:
                    worker.run()
                else:
                    serve_api(config, database, flag)
        finally:
            flag.set()
            database.close()
            portable.marker(token).unlink(missing_ok=True)


def serve_api(config, database, stop):
    import uvicorn
    from starlette.responses import JSONResponse

    from upload_platform.api.app import create_app

    app = create_app(config, database=database)
    app.state.portable_stopping = stop
    guard = Lock()
    writes = 0
    closing = False

    async def managed_app(scope, receive, send):
        nonlocal writes
        if scope["type"] != "http" or scope["method"] not in {"POST", "PATCH", "DELETE", "PUT"}:
            await app(scope, receive, send)
            return
        path = scope["path"]
        finishes_maintenance = (
            path.startswith("/api/v1/account-maintenance/")
            and path.rsplit("/", 1)[-1] in {"process", "complete", "identified"}
        ) or (path.startswith("/api/v1/account-login-sessions/") and path.endswith("/cancel"))
        with guard:
            reject = closing or (stop.is_set() and not finishes_maintenance)
            if not reject:
                writes += 1
        if reject:
            response = JSONResponse({"code": "portable_stopping", "message": "平台正在退出"}, 503)
            await response(scope, receive, send)
            return
        try:
            await app(scope, receive, send)
        finally:
            with guard:
                writes -= 1

    from urllib.parse import urlsplit

    port = urlsplit(config.api_url).port or 8765
    server = uvicorn.Server(
        uvicorn.Config(
            managed_app,
            host="127.0.0.1",
            port=port,
            proxy_headers=False,
            access_log=False,
            lifespan="on",
        )
    )

    def watch():
        nonlocal closing
        stop.wait()
        sessions = app.state.login_sessions
        while True:
            with guard:
                with sessions.lock:
                    login_running = bool(sessions.threads)
                with database.read() as conn:
                    maintaining = (
                        conn.exec_driver_sql(
                            "SELECT 1 FROM account_maintenance WHERE "
                            "status IN ('STARTING','RUNNING','VERIFYING') "
                            "AND json_extract(execution,'$.exit_confirmed') IS NOT 1 LIMIT 1"
                        ).first()
                        is not None
                    )
                if not writes and not login_running and not maintaining:
                    closing = True
                    server.should_exit = True
                    return
            time.sleep(0.25)

    Thread(target=watch, daemon=True).start()
    server.run()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--inspect-engine", type=Path)
    parser.add_argument("--build-id")
    parser.add_argument("--inspect-baidu-engine", type=Path)
    parser.add_argument("--baidu-build-id")
    parser.add_argument("--inspect-gdrive-engine", type=Path)
    parser.add_argument("--gdrive-build-id")
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--home", type=Path)
    parser.add_argument("--role", choices=ROLES)
    parser.add_argument("--deployment")
    parser.add_argument("--token")
    parser.add_argument("--api-url", default=ADDRESS)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--engine-instance")
    args = parser.parse_args()
    try:
        if args.inspect_engine is not None and args.build_id:
            print(json.dumps(engine_capabilities(args.inspect_engine.resolve(), args.build_id)))
        elif args.inspect_baidu_engine is not None and args.baidu_build_id:
            print(
                json.dumps(
                    baidu_engine_capabilities(
                        args.inspect_baidu_engine.resolve(), args.baidu_build_id
                    )
                )
            )
        elif args.inspect_gdrive_engine is not None and args.gdrive_build_id:
            print(
                json.dumps(
                    gdrive_engine_capabilities(
                        args.inspect_gdrive_engine.resolve(), args.gdrive_build_id
                    )
                )
            )
        elif (
            args.bundle
            and args.home
            and args.role
            and args.config
            and is_deployment_id(args.deployment)
            and (args.token and re.fullmatch(r"[0-9a-f]{32}", args.token))
        ):
            serve(
                Portable(args.bundle, args.home, api_url=args.api_url),
                args.role,
                args.deployment,
                args.token,
                config_path=args.config,
                engine_instance=args.engine_instance,
            )
        else:
            parser.error("supply the engine or managed role arguments")
    except Problem as exc:
        print(exc.message, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
