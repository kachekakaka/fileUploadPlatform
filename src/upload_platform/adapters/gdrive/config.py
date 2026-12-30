from dataclasses import dataclass
import json
from pathlib import Path
from urllib.parse import urlsplit

from upload_platform.domain.core import Problem
from upload_platform.infrastructure.files import (
    is_reparse_point,
    lexical_root,
    reject_reparse_root,
)

MAX_OAUTH_CLIENT_FILE_BYTES = 64 * 1024
ALLOWED_PROXY_SCHEMES = frozenset({"http", "https", "socks5", "socks5h"})


def _redact_proxy_url(raw: str | None) -> str | None:
    if raw is None:
        return None
    try:
        parsed = urlsplit(raw)
        if parsed.username or parsed.password:
            host = parsed.hostname or "<invalid>"
            port = f":{parsed.port}" if parsed.port else ""
            return f"{parsed.scheme}://<REDACTED>@{host}{port}"
    except ValueError:
        return "<invalid_proxy_url>"
    return raw


def validate_explicit_proxy_url(raw: str | None) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise Problem("configuration", "Google Drive 代理地址 proxy_url 必须为字符串或 null")
    cleaned = raw.strip()
    if not cleaned:
        return None
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise Problem("configuration", "Google Drive 代理地址 proxy_url 包含空白或控制字符")
    try:
        parsed = urlsplit(cleaned)
        port = parsed.port
    except ValueError as exc:
        raise Problem(
            "configuration", "Google Drive 代理地址 proxy_url 端口或 URL 格式无效"
        ) from exc
    if (
        parsed.scheme.lower() not in ALLOWED_PROXY_SCHEMES
        or not parsed.hostname
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
        or (port is not None and not (1 <= port <= 65535))
    ):
        raise Problem(
            "configuration",
            "Google Drive 代理地址 proxy_url 仅支持 http://、https:// 或 socks5:// 且须提供合法主机",
        )
    return cleaned


def _validate_local_abs_path(path_obj: Path, label: str) -> None:
    if not isinstance(path_obj, Path) or not path_obj.is_absolute():
        raise Problem("configuration", f"{label}必须使用明确的本机绝对路径")
    try:
        lexical_root(str(path_obj))
    except Problem as exc:
        raise Problem(
            "configuration", f"{label}必须是明确的本机绝对路径（拒绝相对路径、UNC 与 ADS）"
        ) from exc


@dataclass(frozen=True, repr=False)
class GDriveEngineConfig:
    """Google Drive 独立引擎部署配置（与 Core 数据根、Bilibili 私有根、百度私有根两两严格分离）。"""

    executable: Path
    build_id: str
    state_root: Path
    capabilities_file: Path
    oauth_client_file: Path
    proxy_url: str | None = None
    allow_test_engine: bool = False
    test_arguments: tuple[str, ...] = ()

    def __post_init__(self):
        for p, label in (
            (self.executable, "Google Drive 引擎可执行文件"),
            (self.state_root, "Google Drive 私有状态根目录"),
            (self.capabilities_file, "Google Drive 能力清单文件"),
            (self.oauth_client_file, "Google Drive OAuth 客户端凭据文件"),
        ):
            _validate_local_abs_path(p, label)
            reject_reparse_root(str(p.parent))
            if p.exists() and is_reparse_point(p):
                raise Problem("configuration", f"{label}不能为符号链接或重解析点")

        normalized_proxy = validate_explicit_proxy_url(self.proxy_url)
        object.__setattr__(self, "proxy_url", normalized_proxy)

        if (
            not isinstance(self.build_id, str)
            or not self.build_id
            or type(self.allow_test_engine) is not bool
        ):
            raise Problem("configuration", "Google Drive 引擎构建标识或测试配置无效")
        if self.build_id.endswith("-fixture") and not self.allow_test_engine:
            raise Problem("configuration", "Google Drive 测试引擎不能用于普通运行环境")
        if self.test_arguments and (
            not self.allow_test_engine or not self.build_id.endswith("-fixture")
        ):
            raise Problem("configuration", "额外启动参数仅用于独立测试 Fixture")
        if not isinstance(self.test_arguments, tuple) or any(
            not isinstance(x, str) or "\x00" in x for x in self.test_arguments
        ):
            raise Problem("configuration", "Google Drive 测试引擎参数数组无效")

    def __repr__(self) -> str:
        return (
            f"GDriveEngineConfig(executable={self.executable!r}, build_id={self.build_id!r}, "
            f"state_root={self.state_root!r}, capabilities_file={self.capabilities_file!r}, "
            f"oauth_client_file={self.oauth_client_file!r}, "
            f"proxy_url={_redact_proxy_url(self.proxy_url)!r}, "
            f"allow_test_engine={self.allow_test_engine!r})"
        )

    @property
    def command(self) -> list[str]:
        return [str(self.executable), *self.test_arguments]

    def oauth_client_status(self) -> str | None:
        """只读核查私有 OAuth 桌面客户端凭据文件状态，绝不读取或回显密钥原文。"""
        p = self.oauth_client_file
        try:
            if not p.exists():
                return "oauth_client_not_configured"
            if is_reparse_point(p) or not p.is_file():
                return "oauth_client_invalid"
            size = p.stat().st_size
            if size == 0 or size > MAX_OAUTH_CLIENT_FILE_BYTES:
                return "oauth_client_invalid"
            with p.open("rb") as stream:
                raw = json.loads(stream.read(MAX_OAUTH_CLIENT_FILE_BYTES + 1).decode("utf-8-sig"))
            if not isinstance(raw, dict):
                return "oauth_client_invalid"
            section = raw.get("installed") or raw.get("web") or raw
            if not isinstance(section, dict):
                return "oauth_client_invalid"
            cid = section.get("client_id")
            csec = section.get("client_secret")
            if (
                not isinstance(cid, str)
                or not cid.strip()
                or not isinstance(csec, str)
                or not csec.strip()
            ):
                return "oauth_client_invalid"
            return None
        except (OSError, UnicodeDecodeError, ValueError):
            return "oauth_client_invalid"

    @classmethod
    def load(cls, path) -> "GDriveEngineConfig":
        try:
            cfg_path = Path(path)
            with cfg_path.open("rb") as stream:
                raw_bytes = stream.read(MAX_OAUTH_CLIENT_FILE_BYTES + 1)
            if len(raw_bytes) > MAX_OAUTH_CLIENT_FILE_BYTES:
                raise ValueError("config file too large")
            value = json.loads(raw_bytes.decode("utf-8-sig"))
            if not isinstance(value, dict):
                raise ValueError("expected json object")
            for key in ("executable", "state_root", "capabilities_file", "oauth_client_file"):
                if not isinstance(value.get(key), str):
                    raise ValueError(f"missing {key}")
                value[key] = Path(value[key])
            if "test_arguments" in value:
                value["test_arguments"] = tuple(value["test_arguments"])
            return cls(**value)
        except Problem:
            raise
        except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError) as exc:
            raise Problem("configuration", "无法读取 Google Drive 部署配置") from exc

    def capabilities(self) -> dict:
        try:
            value = json.loads(self.capabilities_file.read_text(encoding="utf-8"))
            if (
                type(value["protocol_version"]) is not int
                or value["protocol_version"] != 1
                or value["engine_build_id"] != self.build_id
                or value.get("chunk_concurrency") != 1
                or value.get("implemented_conflict_fail") is not True
                or value.get("implemented_zero_byte") is not True
                or value.get("implemented_empty_dir") is not True
            ):
                raise ValueError()
            if value.get("fixture_mode") is True and not self.allow_test_engine:
                raise ValueError()
            if not self.executable.is_file():
                raise ValueError()
            return value
        except (OSError, KeyError, ValueError, TypeError) as exc:
            raise Problem(
                "engine_incompatible", "Google Drive 引擎或固定能力清单不兼容", 409
            ) from exc
