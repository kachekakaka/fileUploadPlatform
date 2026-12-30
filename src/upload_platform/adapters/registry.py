"""显式平台注册表：集中管理平台能力声明、账号绑定、目标校验与执行分发，拒绝未知平台回落到 Fake。"""

from dataclasses import dataclass
from typing import Callable

from upload_platform.application.contracts import (
    normalize_baidu_remote_path,
    normalize_cloud_remote_path,
)
from upload_platform.domain.core import Problem


@dataclass(frozen=True)
class PlatformSpec:
    id: str
    allowed_modes: frozenset[str]
    min_concurrency: int
    max_concurrency: int
    supports_directories: bool
    bind_account: Callable[[dict, dict], None]
    check_account_unchanged: Callable[[dict, dict], bool]
    validate_item: Callable[[dict, object], None]
    validate_directory: Callable[[dict, object], None]
    describe: Callable[[object, dict, int], dict]


def _bind_fake(account: dict, target: dict) -> None:
    return None


def _unchanged_fake(account: dict, target: dict) -> bool:
    return True


def _validate_fake_item(item: dict, config: object, *, capabilities=None) -> None:
    if item["mode"] not in ("multipart", "independent"):
        raise Problem("invalid_manifest", "模拟平台当前仅支持视频投稿单元")


def _reject_directories(directory_item: dict, config: object, *, capabilities=None) -> None:
    raise Problem(
        "unsupported_operation", f"平台 {directory_item['target']['platform']} 不支持目录操作"
    )


def _describe_fake(
    config: object, login_capabilities: dict, available: int, *, prefetched_caps=None
) -> dict:
    return {
        "id": "fake",
        "implemented": True,
        "configured": True,
        "enabled": True,
        "reason": None,
        "available_accounts": available,
        "engine_build": None,
        "capabilities": {"login": False, "multipart": True, "remote_query": False},
    }


def _bind_bilibili(account: dict, target: dict) -> None:
    mid = account.get("remote_user_id")
    if not mid:
        raise Problem("invalid_account", "Bilibili 账号缺少远端 MID")
    target["expected_mid"] = mid


def _unchanged_bilibili(account: dict, target: dict) -> bool:
    return target.get("expected_mid") == account.get("remote_user_id")


def _validate_bilibili_item(item: dict, config: object, *, capabilities=None) -> None:
    if item["mode"] not in ("multipart", "independent"):
        raise Problem("invalid_manifest", "Bilibili 仅支持 multipart/independent 视频单元")
    from upload_platform.adapters.bilibili.mapping import validate_item

    validate_item(item, config.bilibili, capabilities=capabilities)


def _resolve_engine_capabilities(deployment, platform: str, prefetched_caps):
    """单次请求内优先复用已读取的能力字典，否则现读；始终保持错误语义一致。"""
    if prefetched_caps is not None and platform in prefetched_caps:
        raw_caps, error = prefetched_caps[platform]
        return (raw_caps or {}), error
    if deployment is None:
        return {}, "engine_not_configured"
    try:
        return deployment.capabilities(), None
    except Problem as exc:
        return {}, exc.code


def _describe_bilibili(
    config: object, login_capabilities: dict, available: int, *, prefetched_caps=None
) -> dict:
    deployment = config.bilibili
    gui_login = login_capabilities["gui_login"]
    login = (gui_login.get("by_platform") or {}).get("bilibili", gui_login)
    engine, error = _resolve_engine_capabilities(deployment, "bilibili", prefetched_caps)
    if error is None and (
        engine.get("upload_ready") is not True
        or not (
            engine.get("verified_publish_modes")
            or (deployment.allow_self_only and engine.get("supports_self_only") is True)
        )
    ):
        error = "upload_not_open"
    return {
        "id": "bilibili",
        "implemented": True,
        "configured": deployment is not None,
        "enabled": error is None,
        "reason": error,
        "available_accounts": available,
        "engine_build": engine.get("engine_build_id"),
        "capabilities": {
            "login": login["available"],
            "login_reason": login["reason"],
            "multipart": True,
            "self_only": bool(
                deployment
                and not error
                and engine.get("supports_self_only") is True
                and (
                    deployment.allow_self_only
                    or "self_only" in engine.get("verified_publish_modes", [])
                )
            ),
            "hide_in_space": bool(
                deployment
                and not error
                and engine.get("supports_hide_in_space") is True
                and (deployment.allow_hide_in_space or engine.get("verified_hide_in_space") is True)
            ),
            "remote_query": True,
        },
    }


def _bind_baidu(account: dict, target: dict) -> None:
    uid = account.get("remote_user_id")
    if not uid or not account.get("credential_reference"):
        raise Problem("invalid_account", "百度网盘账号缺少稳定 UID 或凭据引用")
    target["expected_uid"] = uid


def _unchanged_baidu(account: dict, target: dict) -> bool:
    return target.get("expected_uid") == account.get("remote_user_id")


def _validate_baidu_target_and_engine(
    target: dict, remote_path: str, config: object, capabilities=None
) -> None:
    deployment = getattr(config, "baidu", None)
    if deployment is None:
        raise Problem("engine_not_configured", "尚未配置百度网盘引擎", 409)
    if capabilities is None:
        capabilities = deployment.capabilities()
    if target["options"].get("conflict_policy") != "fail":
        raise Problem("UNSUPPORTED_OPTION", "百度网盘首版冲突策略仅支持 fail")
    if capabilities.get("implemented_conflict_fail") is not True:
        raise Problem("UNSUPPORTED_OPTION", "当前百度引擎构建不支持 fail 冲突策略", 409)
    try:
        normalize_baidu_remote_path(remote_path)
    except ValueError as exc:
        raise Problem("invalid_path", str(exc)) from exc
    target["engine_build_id"] = deployment.build_id


def _validate_baidu_item(item: dict, config: object, *, capabilities=None) -> None:
    if item["mode"] != "file_set":
        raise Problem("invalid_manifest", "百度网盘仅支持 file_set 通用文件单元")
    _validate_baidu_target_and_engine(item["target"], item["remote_path"], config, capabilities)


def _validate_baidu_directory(directory_item: dict, config: object, *, capabilities=None) -> None:
    _validate_baidu_target_and_engine(
        directory_item["target"], directory_item["remote_path"], config, capabilities
    )


def _describe_baidu(
    config: object, login_capabilities: dict, available: int, *, prefetched_caps=None
) -> dict:
    deployment = getattr(config, "baidu", None)
    gui_login = login_capabilities.get("gui_login", {})
    baidu_login = (gui_login.get("by_platform") or {}).get("baidu")
    engine, error = _resolve_engine_capabilities(deployment, "baidu", prefetched_caps)
    if error is None and engine.get("supervised_exec") is not True:
        error = "execution_not_implemented"
    login_available = bool(baidu_login and baidu_login.get("available")) if baidu_login else False
    login_reason = (
        baidu_login.get("reason")
        if baidu_login is not None
        else (error or "engine_interaction_incompatible")
    )
    implemented = deployment is not None and error != "execution_not_implemented"
    return {
        "id": "baidu",
        "implemented": implemented,
        "configured": deployment is not None,
        "enabled": error is None,
        "reason": error,
        "available_accounts": available,
        "engine_build": engine.get("engine_build_id"),
        "capabilities": {
            "login": login_available,
            "login_reason": login_reason,
            "multipart": False,
            "file_set": True,
            "empty_dir": bool(error is None and engine.get("implemented_empty_dir", False)),
            "zero_byte": bool(error is None and engine.get("implemented_zero_byte", False)),
            "conflict_fail": bool(error is None and engine.get("implemented_conflict_fail", False)),
            "remote_query": error is None,
            "remote_directory_browse": error is None,
            "auth_routes": list(engine.get("auth_routes", ["qr"])) if error is None else [],
            "verified_execution": bool(
                error is None and engine.get("verified_supervised_exec", False)
            ),
        },
    }


def _bind_gdrive(account: dict, target: dict) -> None:
    uid_val = account.get("remote_user_id")
    if not uid_val or not account.get("credential_reference"):
        raise Problem("invalid_account", "Google Drive 账号缺少稳定标识或凭据引用")
    target["expected_uid"] = uid_val


def _unchanged_gdrive(account: dict, target: dict) -> bool:
    return target.get("expected_uid") == account.get("remote_user_id")


def _validate_gdrive_target_and_engine(
    target: dict, remote_path: str, config: object, capabilities=None
) -> None:
    deployment = getattr(config, "gdrive", None)
    if deployment is None:
        raise Problem("engine_not_configured", "尚未配置 Google Drive 引擎", 409)
    if capabilities is None:
        capabilities = deployment.capabilities()
    if target["options"].get("conflict_policy") != "fail":
        raise Problem("UNSUPPORTED_OPTION", "Google Drive 首版冲突策略仅支持 fail")
    if capabilities.get("implemented_conflict_fail") is not True:
        raise Problem("UNSUPPORTED_OPTION", "当前 Google Drive 引擎构建不支持 fail 冲突策略", 409)
    try:
        normalize_cloud_remote_path(remote_path)
    except ValueError as exc:
        raise Problem("invalid_path", str(exc)) from exc
    target["engine_build_id"] = deployment.build_id


def _validate_gdrive_item(item: dict, config: object, *, capabilities=None) -> None:
    if item["mode"] != "file_set":
        raise Problem("invalid_manifest", "Google Drive 仅支持 file_set 通用文件单元")
    _validate_gdrive_target_and_engine(item["target"], item["remote_path"], config, capabilities)


def _validate_gdrive_directory(directory_item: dict, config: object, *, capabilities=None) -> None:
    _validate_gdrive_target_and_engine(
        directory_item["target"], directory_item["remote_path"], config, capabilities
    )


def _describe_gdrive(
    config: object, login_capabilities: dict, available: int, *, prefetched_caps=None
) -> dict:
    deployment = getattr(config, "gdrive", None)
    gui_login = login_capabilities.get("gui_login", {})
    gdrive_login = (gui_login.get("by_platform") or {}).get("gdrive")
    engine, error = _resolve_engine_capabilities(deployment, "gdrive", prefetched_caps)
    if error is None and engine.get("supervised_exec") is not True:
        error = "execution_not_implemented"
    if error is None and deployment is not None:
        oauth_status = deployment.oauth_client_status()
        if oauth_status is not None:
            error = oauth_status
    login_available = (
        bool(gdrive_login and gdrive_login.get("available")) if gdrive_login else False
    )
    login_reason = (
        gdrive_login.get("reason")
        if gdrive_login is not None
        else (error or "engine_interaction_incompatible")
    )
    implemented = deployment is not None and error != "execution_not_implemented"
    return {
        "id": "gdrive",
        "implemented": implemented,
        "configured": deployment is not None,
        "enabled": error is None,
        "reason": error,
        "available_accounts": available,
        "engine_build": engine.get("engine_build_id"),
        "capabilities": {
            "login": login_available,
            "login_reason": login_reason,
            "multipart": False,
            "file_set": True,
            "empty_dir": bool(engine.get("implemented_empty_dir", False))
            if deployment is not None
            and error in (None, "oauth_client_not_configured", "oauth_client_invalid")
            else False,
            "zero_byte": bool(engine.get("implemented_zero_byte", False))
            if deployment is not None
            and error in (None, "oauth_client_not_configured", "oauth_client_invalid")
            else False,
            "conflict_fail": bool(engine.get("implemented_conflict_fail", False))
            if deployment is not None
            and error in (None, "oauth_client_not_configured", "oauth_client_invalid")
            else False,
            "remote_query": error is None,
            "remote_directory_browse": error is None,
            "auth_routes": list(engine.get("auth_routes", ["oauth_pkce"])) if error is None else [],
            "verified_execution": bool(
                error is None and engine.get("verified_supervised_exec", False)
            ),
        },
    }


REGISTRY: dict[str, PlatformSpec] = {
    "bilibili": PlatformSpec(
        id="bilibili",
        allowed_modes=frozenset({"multipart", "independent"}),
        min_concurrency=1,
        max_concurrency=3,
        supports_directories=False,
        bind_account=_bind_bilibili,
        check_account_unchanged=_unchanged_bilibili,
        validate_item=_validate_bilibili_item,
        validate_directory=_reject_directories,
        describe=_describe_bilibili,
    ),
    "baidu": PlatformSpec(
        id="baidu",
        allowed_modes=frozenset({"file_set"}),
        min_concurrency=1,
        max_concurrency=1,
        supports_directories=True,
        bind_account=_bind_baidu,
        check_account_unchanged=_unchanged_baidu,
        validate_item=_validate_baidu_item,
        validate_directory=_validate_baidu_directory,
        describe=_describe_baidu,
    ),
    "gdrive": PlatformSpec(
        id="gdrive",
        allowed_modes=frozenset({"file_set"}),
        min_concurrency=1,
        max_concurrency=1,
        supports_directories=True,
        bind_account=_bind_gdrive,
        check_account_unchanged=_unchanged_gdrive,
        validate_item=_validate_gdrive_item,
        validate_directory=_validate_gdrive_directory,
        describe=_describe_gdrive,
    ),
    "fake": PlatformSpec(
        id="fake",
        allowed_modes=frozenset({"multipart", "independent"}),
        min_concurrency=1,
        max_concurrency=100,
        supports_directories=False,
        bind_account=_bind_fake,
        check_account_unchanged=_unchanged_fake,
        validate_item=_validate_fake_item,
        validate_directory=_reject_directories,
        describe=_describe_fake,
    ),
}

REGISTERED_PLATFORMS: tuple[str, ...] = tuple(REGISTRY.keys())


def get_platform(platform_id: str) -> PlatformSpec:
    spec = REGISTRY.get(platform_id)
    if spec is None:
        raise Problem("unsupported_platform", f"不支持的平台: {platform_id}")
    return spec


def probe_engine_capabilities(config: object) -> dict[str, tuple[dict | None, str | None]]:
    """单次请求内按平台只读一次 capabilities.json，不跨请求缓存。"""
    result: dict[str, tuple[dict | None, str | None]] = {}
    for platform in ("bilibili", "baidu", "gdrive"):
        deployment = getattr(config, platform, None)
        if deployment is None:
            result[platform] = (None, "engine_not_configured")
            continue
        try:
            result[platform] = (deployment.capabilities(), None)
        except Problem as exc:
            result[platform] = (None, exc.code)
    return result


def list_platform_descriptors(
    config: object,
    login_capabilities: dict,
    available_accounts: dict[str, int],
    *,
    prefetched_caps: dict[str, tuple[dict | None, str | None]] | None = None,
) -> list[dict]:
    items = [
        spec.describe(
            config,
            login_capabilities,
            available_accounts.get(spec.id, 0),
            prefetched_caps=prefetched_caps,
        )
        for spec in REGISTRY.values()
    ]
    for entry in items:
        reason = config.engine_reason(entry["id"])
        if entry["enabled"] and reason:
            entry.update(enabled=False, reason=reason)
            capabilities = entry["capabilities"]
            capabilities.update(login=False, login_reason=reason, remote_query=False)
            if "remote_directory_browse" in capabilities:
                capabilities["remote_directory_browse"] = False
    return items
