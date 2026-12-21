from dataclasses import dataclass
import os
from pathlib import Path
from urllib.parse import urlsplit

from upload_platform.domain.core import Problem
from upload_platform.infrastructure.engine_isolation import EngineIsolation
from upload_platform.infrastructure.files import (
    DEFAULT_MAX_MANIFEST_BYTES as DEFAULT_MAX_MANIFEST_BYTES,
    MAX_MANIFEST_BYTES_CEILING as MAX_MANIFEST_BYTES_CEILING,
    manifest_limit_from_env as manifest_limit_from_env,
    validate_max_manifest_bytes as validate_max_manifest_bytes,
)


@dataclass(frozen=True)
class Config:
    data_dir: Path
    api_url: str = "http://127.0.0.1:8765"
    heartbeat_seconds: float = 10
    lease_seconds: float = 30
    handshake_timeout: float = 10
    cancel_timeout: float = 10
    execution_timeout: float = 300
    poll_seconds: float = 0.25
    busy_timeout_ms: int = 5000
    max_manifest_bytes: int = DEFAULT_MAX_MANIFEST_BYTES
    requests_dir: Path | None = None
    bilibili: object | None = None
    baidu: object | None = None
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
        if not self.data_dir.is_absolute():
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
        if self.requests_dir is not None:
            lexical_root(str(self.requests_dir))
        if self.dashboard_dir is not None:
            lexical_root(str(self.dashboard_dir))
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
        if not 0 < self.heartbeat_seconds < self.lease_seconds:
            raise Problem("configuration", "租期必须大于正数心跳间隔")
        if (
            min(
                self.handshake_timeout,
                self.cancel_timeout,
                self.execution_timeout,
                self.poll_seconds,
            )
            <= 0
        ):
            raise Problem("configuration", "等待超时和轮询周期必须大于零")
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

    @classmethod
    def from_env(cls):
        directory = os.environ.get("UPLOAD_PLATFORM_DATA_DIR")
        if not directory:
            raise Problem("configuration", "请设置 UPLOAD_PLATFORM_DATA_DIR 为仓外运行目录")
        values = {
            "data_dir": Path(directory),
            "api_url": os.getenv("UPLOAD_PLATFORM_API_URL", "http://127.0.0.1:8765"),
        }
        for field in (
            "heartbeat_seconds",
            "lease_seconds",
            "handshake_timeout",
            "cancel_timeout",
            "execution_timeout",
            "poll_seconds",
        ):
            value = os.getenv("UPLOAD_PLATFORM_" + field.upper())
            if value is not None:
                values[field] = float(value)
        if os.getenv("UPLOAD_PLATFORM_MAX_MANIFEST_BYTES") is not None:
            values["max_manifest_bytes"] = manifest_limit_from_env()
        if os.getenv("UPLOAD_PLATFORM_REQUESTS_DIR"):
            values["requests_dir"] = Path(os.environ["UPLOAD_PLATFORM_REQUESTS_DIR"])
        if os.getenv("UPLOAD_PLATFORM_DASHBOARD_DIR"):
            values["dashboard_dir"] = Path(os.environ["UPLOAD_PLATFORM_DASHBOARD_DIR"])
        if os.getenv("UPLOAD_PLATFORM_BILIBILI_CONFIG"):
            from upload_platform.adapters.bilibili.config import EngineConfig

            values["bilibili"] = EngineConfig.load(os.environ["UPLOAD_PLATFORM_BILIBILI_CONFIG"])
        if os.getenv("UPLOAD_PLATFORM_BAIDU_CONFIG"):
            from upload_platform.adapters.baidu.config import BaiduEngineConfig

            values["baidu"] = BaiduEngineConfig.load(os.environ["UPLOAD_PLATFORM_BAIDU_CONFIG"])
        return cls(**values)
