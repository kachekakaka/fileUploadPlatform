from dataclasses import dataclass
import json
import math
from pathlib import Path
from urllib.parse import urlsplit

from upload_platform.domain.core import Problem
from upload_platform.infrastructure.engine_isolation import EngineIsolation
from upload_platform.infrastructure.files import (
    DEFAULT_MAX_MANIFEST_BYTES as DEFAULT_MAX_MANIFEST_BYTES,
    MAX_MANIFEST_BYTES_CEILING as MAX_MANIFEST_BYTES_CEILING,
    lexical_root,
    validate_max_manifest_bytes as validate_max_manifest_bytes,
)

_MAX_CONFIG_FILE_BYTES = 1024 * 1024
_FLOAT_FIELDS = (
    "heartbeat_seconds",
    "lease_seconds",
    "handshake_timeout",
    "cancel_timeout",
    "execution_timeout",
    "baidu_inspect_timeout",
    "baidu_query_timeout",
    "gdrive_inspect_timeout",
    "gdrive_query_timeout",
    "poll_seconds",
)
_CONFIG_FILE_KEYS = frozenset(
    {
        "data_dir",
        "api_url",
        *_FLOAT_FIELDS,
        "busy_timeout_ms",
        "max_manifest_bytes",
        "requests_dir",
        "dashboard_dir",
        "bilibili_config",
        "baidu_config",
        "gdrive_config",
    }
)


def _require_abs_path(value, label: str) -> Path:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise Problem("configuration", f"{label}必须是本机绝对路径字符串")
    try:
        lexical_root(value)
    except Problem as exc:
        raise Problem(
            "configuration", f"{label}必须是明确的本机绝对路径（不允许 UNC、ADS 或相对路径）"
        ) from exc
    return Path(value)


def _require_number(value, label: str) -> float:
    if type(value) is bool or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise Problem("configuration", f"{label}必须是有限数值")
    return float(value)


@dataclass(frozen=True)
class Config:
    data_dir: Path
    api_url: str = "http://127.0.0.1:8765"
    heartbeat_seconds: float = 10
    lease_seconds: float = 30
    handshake_timeout: float = 30
    cancel_timeout: float = 10
    execution_timeout: float = 300
    baidu_inspect_timeout: float = 45
    baidu_query_timeout: float = 60
    gdrive_inspect_timeout: float = 45
    gdrive_query_timeout: float = 60
    poll_seconds: float = 0.25
    busy_timeout_ms: int = 5000
    max_manifest_bytes: int = DEFAULT_MAX_MANIFEST_BYTES
    requests_dir: Path | None = None
    bilibili: object | None = None
    baidu: object | None = None
    gdrive: object | None = None
    dashboard_dir: Path | None = None
    isolation: EngineIsolation | None = None

    def engine_reason(self, platform):
        return self.isolation.reason(platform) if self.isolation else None

    def require_engine(self, platform):
        reason = self.engine_reason(platform)
        if reason:
            self.isolation.poll()
            message = (
                "引擎暂不可用，正在等待自动恢复"
                if reason == "engine_unavailable"
                else "引擎构建或能力不符"
            )
            raise Problem(reason, message, 409)

    def __post_init__(self):
        if not isinstance(self.data_dir, Path) or not self.data_dir.is_absolute():
            raise Problem("configuration", "运行目录必须是明确的本机绝对路径")
        from upload_platform.infrastructure.files import lexical_root

        lexical_root(str(self.data_dir))
        data = self.data_dir.resolve()
        isolated_roots: list[tuple[str, Path]] = [("Core 数据目录", data)]

        def register_isolated(label: str, candidate: Path) -> None:
            resolved = candidate.resolve()
            for existing_label, existing in isolated_roots:
                if (
                    resolved == existing
                    or resolved.is_relative_to(existing)
                    or existing.is_relative_to(resolved)
                ):
                    raise Problem("configuration", f"{label}必须与 {existing_label} 分离")
            isolated_roots.append((label, resolved))

        if self.bilibili is not None:
            from upload_platform.adapters.bilibili.config import EngineConfig

            if not isinstance(self.bilibili, EngineConfig):
                raise Problem("configuration", "Bilibili 部署配置类型无效")
            register_isolated("Bilibili 引擎私有状态目录", self.bilibili.state_root)
        if self.baidu is not None:
            from upload_platform.adapters.baidu.config import BaiduEngineConfig

            if not isinstance(self.baidu, BaiduEngineConfig):
                raise Problem("configuration", "百度网盘部署配置类型无效")
            register_isolated("百度网盘引擎私有状态目录", self.baidu.state_root)
        if self.gdrive is not None:
            from upload_platform.adapters.gdrive.config import GDriveEngineConfig

            if not isinstance(self.gdrive, GDriveEngineConfig):
                raise Problem("configuration", "Google Drive 部署配置类型无效")
            register_isolated("Google Drive 引擎私有状态目录", self.gdrive.state_root)
        if self.requests_dir is not None:
            if not isinstance(self.requests_dir, Path) or not self.requests_dir.is_absolute():
                raise Problem("configuration", "请求日志目录必须是明确的本机绝对路径")
            lexical_root(str(self.requests_dir))
        if self.dashboard_dir is not None:
            if not isinstance(self.dashboard_dir, Path) or not self.dashboard_dir.is_absolute():
                raise Problem("configuration", "Dashboard 目录必须是明确的本机绝对路径")
            lexical_root(str(self.dashboard_dir))
        if not isinstance(self.api_url, str):
            raise Problem("configuration", "API 地址必须为 http://127.0.0.1:<端口>")
        parsed = urlsplit(self.api_url)
        if (
            parsed.scheme != "http"
            or parsed.hostname != "127.0.0.1"
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path not in ("", "/")
            or not parsed.port
        ):
            raise Problem("configuration", "API 地址必须为 http://127.0.0.1:<端口>")
        for field in _FLOAT_FIELDS:
            _require_number(getattr(self, field), field)
        if not 0 < self.heartbeat_seconds < self.lease_seconds:
            raise Problem("configuration", "租期必须大于正数心跳间隔")
        if (
            min(
                self.handshake_timeout,
                self.cancel_timeout,
                self.execution_timeout,
                self.baidu_inspect_timeout,
                self.baidu_query_timeout,
                self.gdrive_inspect_timeout,
                self.gdrive_query_timeout,
                self.poll_seconds,
            )
            <= 0
        ):
            raise Problem("configuration", "等待超时和轮询周期必须大于零")
        if type(self.busy_timeout_ms) is not int or self.busy_timeout_ms < 0:
            raise Problem("configuration", "busy_timeout_ms 必须为非负整数")
        validate_max_manifest_bytes(self.max_manifest_bytes)

    @property
    def database(self):
        return self.data_dir / "core.sqlite3"

    @property
    def host(self):
        return urlsplit(self.api_url).netloc

    @property
    def request_logs(self):
        return self.requests_dir or self.data_dir / "requests"

    def to_file_dict(
        self,
        *,
        bilibili_config: Path | str | None = None,
        baidu_config: Path | str | None = None,
        gdrive_config: Path | str | None = None,
    ) -> dict:
        payload = {
            "data_dir": str(self.data_dir),
            "api_url": self.api_url,
            "heartbeat_seconds": self.heartbeat_seconds,
            "lease_seconds": self.lease_seconds,
            "handshake_timeout": self.handshake_timeout,
            "cancel_timeout": self.cancel_timeout,
            "execution_timeout": self.execution_timeout,
            "baidu_inspect_timeout": self.baidu_inspect_timeout,
            "baidu_query_timeout": self.baidu_query_timeout,
            "gdrive_inspect_timeout": self.gdrive_inspect_timeout,
            "gdrive_query_timeout": self.gdrive_query_timeout,
            "poll_seconds": self.poll_seconds,
            "busy_timeout_ms": self.busy_timeout_ms,
            "max_manifest_bytes": self.max_manifest_bytes,
        }
        if self.requests_dir is not None:
            payload["requests_dir"] = str(self.requests_dir)
        if self.dashboard_dir is not None:
            payload["dashboard_dir"] = str(self.dashboard_dir)
        if bilibili_config is not None:
            payload["bilibili_config"] = str(bilibili_config)
        if baidu_config is not None:
            payload["baidu_config"] = str(baidu_config)
        if gdrive_config is not None:
            payload["gdrive_config"] = str(gdrive_config)
        return payload

    @classmethod
    def from_file(cls, path: Path | str) -> "Config":
        cfg_path = _require_abs_path(str(path), "配置文件路径")
        try:
            with cfg_path.open("rb") as stream:
                raw_bytes = stream.read(_MAX_CONFIG_FILE_BYTES + 1)
            if len(raw_bytes) > _MAX_CONFIG_FILE_BYTES:
                raise Problem("configuration", "配置文件超过大小上限")
            raw = json.loads(raw_bytes.decode("utf-8-sig"))
        except Problem:
            raise
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise Problem("configuration", f"无法读取运行配置文件：{cfg_path}") from exc
        if not isinstance(raw, dict):
            raise Problem("configuration", "运行配置文件必须为 JSON 对象")
        unknown = sorted(set(raw) - _CONFIG_FILE_KEYS)
        if unknown:
            raise Problem("configuration", f"运行配置文件包含未知字段：{', '.join(unknown)}")
        if "data_dir" not in raw:
            raise Problem("configuration", "运行配置文件缺少必填字段 data_dir")
        values: dict = {"data_dir": _require_abs_path(raw["data_dir"], "data_dir")}
        if "api_url" in raw:
            if not isinstance(raw["api_url"], str):
                raise Problem("configuration", "api_url 必须为字符串")
            values["api_url"] = raw["api_url"]
        for field in _FLOAT_FIELDS:
            if field in raw:
                values[field] = _require_number(raw[field], field)
        if "busy_timeout_ms" in raw:
            if type(raw["busy_timeout_ms"]) is not int:
                raise Problem("configuration", "busy_timeout_ms 必须为非负整数")
            values["busy_timeout_ms"] = raw["busy_timeout_ms"]
        if "max_manifest_bytes" in raw:
            values["max_manifest_bytes"] = validate_max_manifest_bytes(raw["max_manifest_bytes"])
        if raw.get("requests_dir") is not None:
            values["requests_dir"] = _require_abs_path(raw["requests_dir"], "requests_dir")
        if raw.get("dashboard_dir") is not None:
            values["dashboard_dir"] = _require_abs_path(raw["dashboard_dir"], "dashboard_dir")
        if raw.get("bilibili_config") is not None:
            from upload_platform.adapters.bilibili.config import EngineConfig

            bili_path = _require_abs_path(raw["bilibili_config"], "bilibili_config")
            values["bilibili"] = EngineConfig.load(bili_path)
        if raw.get("baidu_config") is not None:
            from upload_platform.adapters.baidu.config import BaiduEngineConfig

            baidu_path = _require_abs_path(raw["baidu_config"], "baidu_config")
            values["baidu"] = BaiduEngineConfig.load(baidu_path)
        if raw.get("gdrive_config") is not None:
            from upload_platform.adapters.gdrive.config import GDriveEngineConfig

            gdrive_path = _require_abs_path(raw["gdrive_config"], "gdrive_config")
            values["gdrive"] = GDriveEngineConfig.load(gdrive_path)
        return cls(**values)
