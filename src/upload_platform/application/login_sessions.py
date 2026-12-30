"""Server-owned QR login. Durable metadata is separate from ephemeral sensitive images."""

import base64
from datetime import datetime, timezone
import json
import logging
import os
import queue
import struct
import threading
import time
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID
import zlib

from pydantic import Field
from sqlalchemy import select, update

from upload_platform.application.accounts import MaintenanceRequest, ProcessIdentity
from upload_platform.application.contracts import Empty, StrictModel
from upload_platform.domain.core import Problem, uid
from upload_platform.infrastructure import database as db
from upload_platform.infrastructure.diagnostics import (
    format_exception_summary,
    format_sanitized_traceback,
)
from upload_platform.infrastructure.windows import (
    EngineImageBusy,
    JobHost,
    ProcessNotStarted,
    stop_verified,
)

logger = logging.getLogger(__name__)


def validate_google_oauth_url(auth_url: str, *, allow_loopback_fixture: bool = False) -> str:
    """严格校验引擎返回的 Google OAuth 授权链接白名单（生产仅允许 https://accounts.google.com/o/oauth2/）。"""
    if not isinstance(auth_url, str) or not auth_url or len(auth_url) > 4096:
        raise ValueError("invalid oauth url")
    if auth_url != auth_url.strip() or any(
        ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in auth_url
    ):
        raise ValueError("invalid oauth url")
    parsed = urlsplit(auth_url)
    if parsed.username or parsed.password or parsed.fragment or not parsed.query:
        raise ValueError("invalid oauth url")
    if (
        parsed.scheme == "https"
        and parsed.netloc == "accounts.google.com"
        and parsed.path.startswith("/o/oauth2/")
    ):
        return auth_url
    if (
        allow_loopback_fixture
        and parsed.scheme == "http"
        and parsed.hostname == "127.0.0.1"
        and parsed.port is not None
        and parsed.path == "/o/oauth2/v2/auth"
    ):
        return auth_url
    raise ValueError("untrusted oauth host")


class LoginRequest(StrictModel):
    platform: Literal["bilibili", "baidu", "gdrive"] = "bilibili"
    account_id: str | None = None


class LoginEvent(StrictModel):
    type: Literal["login_qr_ready", "login_oauth_ready", "login_progress"]
    protocol_version: Literal[1]
    interaction_version: Literal[1]
    engine_build_id: str
    operation_id: UUID
    seq: int = Field(strict=True, gt=0)
    challenge_id: UUID | None = None
    png_base64: str | None = Field(default=None, max_length=175000)
    auth_url: str | None = Field(default=None, max_length=4096)
    deadline_at: int | None = Field(default=None, strict=True)
    expires_at: None = None
    expiry_source: Literal["local"] | None = None
    phase: Literal["waiting_confirmation", "verifying_identity"] | None = None


class LoginError(StrictModel):
    code: str
    message: str


class AccountSummary(StrictModel):
    id: str
    platform: str
    reference: str
    remote_user_id: str | None
    display_name: str
    enabled: bool
    availability: Literal["ready", "disabled", "blocked"]
    block_reasons: list[str]
    preferences: dict | None = None


class Challenge(StrictModel):
    kind: Literal["qr", "oauth_url"] = "qr"
    challenge_id: str
    image_path: str | None = None
    auth_url: str | None = None
    expires_at: None = None
    deadline_at: str
    expiry_source: Literal["local"] = "local"


class LoginView(StrictModel):
    session_id: str
    operation_id: str
    platform: Literal["bilibili", "baidu", "gdrive"] = "bilibili"
    account_id: str | None
    revision: int
    phase: Literal[
        "queued",
        "waiting_for_executions",
        "starting",
        "waiting_confirmation",
        "verifying_identity",
        "waiting_for_account",
        "finalizing",
        "cancelling",
        "recovering",
        "finished",
    ]
    outcome: Literal["succeeded", "cancelled", "expired", "failed"] | None
    created_at: str
    updated_at: str
    can_cancel: bool
    can_resume: bool
    can_retry: bool
    challenge: Challenge | None
    account_summary: AccountSummary | None
    error: LoginError | None


class LoginList(StrictModel):
    items: list[LoginView]


class PlatformLoginStatus(StrictModel):
    available: bool
    reason: str | None = None


class GuiLoginCapability(StrictModel):
    version: Literal[1] = 1
    available: bool
    reason: str | None
    platforms: list[Literal["bilibili", "baidu", "gdrive"]]
    by_platform: dict[Literal["bilibili", "baidu", "gdrive"], PlatformLoginStatus] | None = None


class SystemCapabilities(StrictModel):
    gui_login: GuiLoginCapability


def utc(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")


def public_block_reasons(reasons):
    allowed = {"maintenance", "credential_unverified", "credential_invalid"}
    return sorted({r if r in allowed else "account_blocked" for r in reasons})


def summary(account, blocks):
    reasons = public_block_reasons(x["reason"] for x in blocks)
    raw_prefs = account.get("preferences")
    safe_prefs = None
    if account.get("platform") == "baidu" and isinstance(raw_prefs, dict):
        safe_prefs = {
            k: raw_prefs[k]
            for k in ("default_remote_directory", "recent_remote_directories", "vip_type")
            if k in raw_prefs
        }
    elif account.get("platform") == "gdrive" and isinstance(raw_prefs, dict):
        safe_prefs = {
            k: raw_prefs[k]
            for k in (
                "default_remote_directory",
                "default_remote_directory_id",
                "recent_remote_directories",
            )
            if k in raw_prefs
        }
    return AccountSummary(
        **{
            k: account[k]
            for k in ("id", "platform", "reference", "remote_user_id", "display_name", "enabled")
        },
        availability="disabled" if not account["enabled"] else "blocked" if reasons else "ready",
        block_reasons=reasons,
        preferences=safe_prefs,
    ).model_dump(exclude_none=False)


def validate_png(encoded):
    """安全校验引擎返回的二维码 PNG（支持灰度、索引调色板 1/2/4/8 位及 RGB/RGBA，严格校验 CRC 与解压上限）。"""
    raw = base64.b64decode(encoded, validate=True)
    if len(raw) > 128 * 1024 or raw[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("invalid image")
    offset, width, height, depth, color = 8, 0, 0, 0, 0
    payload, ended, has_plte = bytearray(), False, False
    ancillary_allowed = {b"tRNS", b"pHYs", b"sRGB", b"gAMA", b"cHRM", b"bKGD"}
    while offset < len(raw):
        if offset + 12 > len(raw):
            raise ValueError("invalid image")
        size = struct.unpack_from(">I", raw, offset)[0]
        if offset + 12 + size > len(raw):
            raise ValueError("invalid image")
        kind = raw[offset + 4 : offset + 8]
        data = raw[offset + 8 : offset + 8 + size]
        crc = struct.unpack_from(">I", raw, offset + 8 + size)[0]
        if zlib.crc32(kind + data) & 0xFFFFFFFF != crc:
            raise ValueError("invalid image")
        if kind == b"IHDR" and offset == 8 and size == 13:
            width, height, depth, color, compression, filtering, interlace = struct.unpack(
                ">IIBBBBB", data
            )
            valid_mode = (color in (0, 3) and depth in (1, 2, 4, 8)) or (
                color in (2, 6) and depth == 8
            )
            if (
                not (0 < width <= 1024 and 0 < height <= 1024)
                or not valid_mode
                or (compression, filtering, interlace) != (0, 0, 0)
            ):
                raise ValueError("invalid image")
        elif (
            kind == b"PLTE"
            and width
            and color == 3
            and not has_plte
            and not payload
            and 0 < size <= min(768, (1 << depth) * 3)
            and size % 3 == 0
        ):
            has_plte = True
        elif kind == b"IDAT" and width:
            payload.extend(data)
        elif kind == b"IEND" and size == 0 and offset + 12 == len(raw):
            ended = True
        elif kind in ancillary_allowed and width:
            pass
        else:
            raise ValueError("invalid image")
        offset += size + 12
    if not ended or (color == 3 and not has_plte):
        raise ValueError("invalid image")
    channels = {0: 1, 2: 3, 3: 1, 6: 4}[color]
    row_bytes = (width * channels * depth + 7) // 8
    expected_len = (row_bytes + 1) * height
    if expected_len > 4 * 1024 * 1024:
        raise ValueError("invalid image")
    decoder = zlib.decompressobj()
    pixels = decoder.decompress(payload, expected_len + 1)
    if not decoder.eof or decoder.unused_data or len(pixels) != expected_len:
        raise ValueError("invalid image")
    if any(pixels[i] > 4 for i in range(0, len(pixels), row_bytes + 1)):
        raise ValueError("invalid image")
    return raw


class LoginSessions:
    def __init__(self, accounts):
        self.accounts, self.service, self.database = accounts, accounts.service, accounts.database
        self.lock = threading.RLock()
        self.threads, self.images, self.oauth_challenges = {}, {}, {}
        self.pending_resumes = set()
        self.stopping = threading.Event()
        self.owner = uid()

    def _platform_login_status(self, platform: str, *, prefetched=None) -> dict:
        reason = None
        try:
            if prefetched is not None and platform in prefetched:
                self.database.config.require_engine(platform)
                engine_caps, err = prefetched[platform]
                if err is not None:
                    return {"available": False, "reason": err}
            else:
                _, engine_caps = self.accounts.deployment_with_capabilities(platform)
            capability = (engine_caps or {}).get("login_interaction", {})
            if platform == "bilibili":
                ok = capability == {
                    "version": 1,
                    "modes": ["terminal", "machine"],
                    "image_type": "image/png",
                }
            elif platform == "gdrive":
                deployment = getattr(self.database.config, "gdrive", None)
                oauth_err = (
                    deployment.oauth_client_status()
                    if deployment is not None
                    else "engine_not_configured"
                )
                if oauth_err is not None:
                    return {"available": False, "reason": oauth_err}
                ok = (
                    isinstance(capability, dict)
                    and capability.get("version") == 1
                    and isinstance(capability.get("modes"), list)
                    and "browser_oauth" in capability.get("modes", [])
                    and capability.get("challenge_kind") == "oauth_url"
                )
            else:
                ok = (
                    isinstance(capability, dict)
                    and capability.get("version") == 1
                    and isinstance(capability.get("modes"), list)
                    and "machine" in capability.get("modes", [])
                    and capability.get("image_type") == "image/png"
                )
            if not ok:
                reason = "engine_interaction_incompatible"
        except Problem as exc:
            reason = exc.code
        return {"available": reason is None, "reason": reason}

    def capabilities(self, *, prefetched=None):
        by_platform = {
            platform: self._platform_login_status(platform, prefetched=prefetched)
            for platform in ("bilibili", "baidu", "gdrive")
        }
        available_platforms = [p for p, st in by_platform.items() if st["available"]]
        any_available = bool(available_platforms)
        if any_available:
            reason = None
        else:
            non_unconfigured = [
                by_platform[p]["reason"]
                for p in ("bilibili", "baidu", "gdrive")
                if by_platform[p]["reason"] != "engine_not_configured"
            ]
            reason = non_unconfigured[0] if non_unconfigured else by_platform["bilibili"]["reason"]
        return {
            "gui_login": {
                "version": 1,
                "available": any_available,
                "reason": reason,
                "platforms": available_platforms or ["bilibili"],
                "by_platform": by_platform,
            }
        }

    @staticmethod
    def _validate_session_row(operation):
        metadata = operation["execution"].get("login_session")
        if not metadata:
            raise Problem("login_session_not_found", "扫码会话不存在", 404)
        if metadata.get("version") != 1:
            raise Problem("login_version_incompatible", "扫码会话版本不兼容", 409)
        return operation

    def _operation_row(self, conn, identifier):
        """只读维护主行并校验会话版本，跳过视图不需要的 waiting_reason 多表查询。"""
        return self._validate_session_row(db.get(conn, db.account_maintenance, identifier))

    def _operation(self, identifier):
        return self._validate_session_row(self.accounts.get(identifier))

    def _set(self, identifier, generation=None, **values):
        with self.database.transaction() as conn:
            operation = db.get(conn, db.account_maintenance, identifier)
            if generation is not None and operation["generation"] != generation:
                raise Problem("maintenance_fenced", "扫码会话已由新代次接管", 409)
            meta = operation["execution"]["login_session"]
            if all(meta.get(k) == v for k, v in values.items()):
                return
            meta = {**meta, **values, "revision": meta["revision"] + 1}
            conn.execute(
                update(db.account_maintenance)
                .where(db.account_maintenance.c.id == identifier)
                .values(
                    execution={**operation["execution"], "login_session": meta},
                    updated_at=self.service.clock(),
                )
            )

    def _build_view(self, operation, account_summary=None):
        identifier = operation["id"]
        meta = operation["execution"]["login_session"]
        phase, outcome = meta["phase"], meta["outcome"]
        challenge = None
        with self.lock:
            image = self.images.get(identifier)
            oauth_item = self.oauth_challenges.get(identifier)
            if (
                image
                and time.time() < image[2]
                and phase == "waiting_confirmation"
                and not meta["cancel_requested"]
            ):
                challenge = Challenge(
                    kind="qr",
                    challenge_id=image[0],
                    deadline_at=utc(image[2]),
                    image_path=f"/api/v1/account-login-sessions/{identifier}/qr?challenge_id={image[0]}",
                )
            elif (
                oauth_item
                and time.time() < oauth_item[2]
                and phase == "waiting_confirmation"
                and not meta["cancel_requested"]
            ):
                challenge = Challenge(
                    kind="oauth_url",
                    challenge_id=oauth_item[0],
                    deadline_at=utc(oauth_item[2]),
                    auth_url=oauth_item[1],
                )
        return LoginView(
            session_id=identifier,
            operation_id=identifier,
            platform=operation.get("platform", "bilibili"),
            account_id=operation["account_id"],
            revision=meta["revision"],
            phase=phase,
            outcome=outcome,
            created_at=utc(operation["created_at"]),
            updated_at=utc(operation["updated_at"]),
            can_cancel=outcome is None
            and not meta["cancel_requested"]
            and phase not in ("finalizing", "recovering", "cancelling"),
            can_resume=phase == "recovering",
            can_retry=outcome in ("failed", "expired", "cancelled"),
            challenge=challenge,
            account_summary=account_summary,
            error=LoginError(code=meta["error"], message="登录未完成，请根据会话状态恢复或重试")
            if meta.get("error")
            else None,
        ).model_dump()

    def view(self, identifier):
        with self.database.read() as conn:
            operation = self._operation_row(conn, identifier)
            meta = operation["execution"]["login_session"]
            account = None
            if operation["account_id"] and meta["outcome"] is not None:
                item = db.get(conn, db.accounts, operation["account_id"])
                blocks = db.many(
                    conn,
                    select(db.account_blocks).where(db.account_blocks.c.account_id == item["id"]),
                )
                account = summary(item, blocks)
        return self._build_view(operation, account)

    def listing(self, active=True, account_id=None):
        with self.database.read() as conn:
            query = select(db.account_maintenance).where(
                db.account_maintenance.c.kind == "login",
                db.account_maintenance.c.execution["login_session"]["version"].as_integer() == 1,
            )
            # Finished metadata can lag the authoritative maintenance result across a crash.
            if active:
                query = query.where(
                    db.account_maintenance.c.execution["login_session"]["outcome"]
                    .as_string()
                    .is_(None)
                )
            if account_id:
                query = query.where(db.account_maintenance.c.account_id == account_id)
            rows = db.many(
                conn, query.order_by(db.account_maintenance.c.created_at.desc()).limit(100)
            )
            account_ids = [
                r["account_id"]
                for r in rows
                if r["account_id"] and r["execution"]["login_session"]["outcome"] is not None
            ]
            summaries = {}
            if account_ids:
                accounts_by_id = {
                    a["id"]: a
                    for a in db.many_in(conn, select(db.accounts), db.accounts.c.id, account_ids)
                }
                blocks_by_id: dict[str, list[dict]] = {}
                for blk in db.many_in(
                    conn, select(db.account_blocks), db.account_blocks.c.account_id, account_ids
                ):
                    blocks_by_id.setdefault(blk["account_id"], []).append(blk)
                for aid, acct in accounts_by_id.items():
                    summaries[aid] = summary(acct, blocks_by_id.get(aid, []))
        return {
            "items": [
                self._build_view(
                    row,
                    summaries.get(row["account_id"])
                    if row["account_id"]
                    and row["execution"]["login_session"]["outcome"] is not None
                    else None,
                )
                for row in rows
            ]
        }

    def create(self, key, body):
        platform = body.platform
        if body.account_id:
            with self.database.read() as conn:
                acct = db.get(conn, db.accounts, body.account_id)
            if "platform" in body.model_fields_set and body.platform != acct["platform"]:
                raise Problem("invalid_account", "请求平台与目标账号所属平台不符", 409)
            platform = acct["platform"]
        platform_status = self._platform_login_status(platform)
        # The idempotent maintenance path replays previous receipts before its engine check.
        if not platform_status["available"] and not self.database.config.engine_reason(platform):
            raise Problem(
                "engine_interaction_incompatible",
                f"当前 {platform} 引擎不支持界面扫码，请配置或升级对应版本",
                409,
            )
        status, receipt = self.accounts.create(
            key,
            MaintenanceRequest(platform=platform, account_id=body.account_id),
            login_session=True,
        )
        self.kick(receipt["session_id"])
        return status, self.view(receipt["session_id"])

    def image(self, identifier, challenge_id):
        with self.database.read() as conn:
            operation = self._operation_row(conn, identifier)
        view = self._build_view(operation)
        with self.lock:
            image = self.images.get(identifier)
            if image and view["challenge"] and image[0] == challenge_id:
                return image[1]
        old = operation["execution"]["login_session"].get("challenge_id")
        raise Problem(
            "login_challenge_expired" if old else "login_qr_not_ready",
            "二维码已失效" if old else "二维码尚未就绪",
            410 if old else 409,
        )

    def cancel(self, identifier, key):
        def action(conn, _):
            operation = db.get(conn, db.account_maintenance, identifier)
            meta = operation["execution"].get("login_session")
            if not meta or meta.get("version") != 1:
                raise Problem("login_session_not_found", "扫码会话不存在", 404)
            if meta["outcome"] is None:
                if meta["phase"] == "finalizing" or operation["status"] in (
                    "VERIFYING",
                    "SUCCEEDED",
                ):
                    raise Problem("login_finalizing", "登录结果正在核验，请查询原会话", 409)
                conn.execute(
                    update(db.account_maintenance)
                    .where(db.account_maintenance.c.id == identifier)
                    .values(
                        execution={
                            **operation["execution"],
                            "login_session": {
                                **meta,
                                "cancel_requested": True,
                                "phase": "cancelling",
                                "revision": meta["revision"] + 1,
                            },
                        },
                        updated_at=self.service.clock(),
                    )
                )
            return {"session_id": identifier}

        self.service.mutate(
            "login-session:cancel:" + identifier, key, Empty(), lambda: None, action, 202
        )
        with self.lock:
            self.images.pop(identifier, None)
            self.oauth_challenges.pop(identifier, None)
        self.kick(identifier)
        value = self.view(identifier)
        return (200 if value["outcome"] else 202), value

    def resume(self, identifier, key):
        self._operation(identifier)
        self.service.mutate(
            "login-session:resume:" + identifier,
            key,
            Empty(),
            lambda: None,
            lambda conn, _: {"session_id": identifier},
            202,
        )
        with self.lock:
            if identifier in self.threads:
                self.pending_resumes.add(identifier)
            else:
                self.kick(identifier)
        return 202, self.view(identifier)

    def start(self):
        for item in self.listing()["items"]:
            self.kick(item["session_id"])

    def kick(self, identifier):
        with self.lock:
            if self.stopping.is_set() or identifier in self.threads:
                return
            thread = threading.Thread(target=self._run, args=(identifier,), daemon=True)
            self.threads[identifier] = thread
            thread.start()

    def close(self):
        self.stopping.set()
        with self.lock:
            threads = list(self.threads.values())
            self.images.clear()
            self.oauth_challenges.clear()
        deadline = time.monotonic() + 90
        for thread in threads:
            thread.join(timeout=max(0, deadline - time.monotonic()))

    def _mark_exit(self, identifier, generation):
        with self.database.transaction() as conn:
            operation = db.get(conn, db.account_maintenance, identifier)
            if operation["generation"] != generation:
                raise Problem("maintenance_fenced", "扫码会话代次已改变", 409)
            conn.execute(
                update(db.account_maintenance)
                .where(db.account_maintenance.c.id == identifier)
                .values(execution={**operation["execution"], "exit_confirmed": True})
            )

    def _unstarted(self, identifier, generation, *, rejected=None, original=None):
        with self.database.transaction() as conn:
            operation = db.get(conn, db.account_maintenance, identifier)
            execution = operation["execution"]
            if operation["generation"] != generation:
                raise Problem("maintenance_fenced", "扫码会话代次已改变", 409)
            if rejected is not None:
                meta = execution["login_session"]
                if (
                    operation["status"] != "STARTING"
                    or execution.get("pid")
                    or execution.get("coordinator_pid") != os.getpid()
                    or meta.get("owner") != self.owner
                    or not meta.get("owner_active")
                    or operation["account_id"] != original["account_id"]
                    or operation["old_credential_reference"] != original["old_credential_reference"]
                ):
                    raise Problem("maintenance_fenced", "扫码会话归属已改变", 409)
                execution = {
                    **execution,
                    "exit_proof": "create_process_rejected",
                    "login_session": {**meta, "error": rejected},
                }
            elif operation["status"] != "WAITING":
                raise Problem("maintenance_fenced", "扫码会话已经启动", 409)
            directory = self.database.config.data_dir / "maintenance" / identifier
            directory.mkdir(parents=True, exist_ok=True)
            conn.execute(
                update(db.account_maintenance)
                .where(db.account_maintenance.c.id == identifier)
                .values(
                    status="VERIFYING",
                    execution={
                        **execution,
                        "exit_confirmed": True,
                        "never_started": True,
                        "result_path": str(directory / "result.json"),
                    },
                )
            )

    def _finish(self, identifier, generation):
        with self.lock:
            self.images.pop(identifier, None)
            self.oauth_challenges.pop(identifier, None)
        self._set(identifier, generation, phase="finalizing")
        _, result = self.accounts.complete(identifier, uid())
        if result["status"] not in ("SUCCEEDED", "FAILED"):
            raise Problem("login_pending_verification", "登录结果仍需核验", 409)
        current = self._operation(identifier)
        meta = current["execution"]["login_session"]
        code = (current.get("result") or {}).get("error")
        outcome = (
            "succeeded"
            if result["status"] == "SUCCEEDED"
            else (
                "cancelled"
                if meta["cancel_requested"]
                else "expired"
                if code in ("LOGIN_LOCAL_TIMEOUT", "QR_EXPIRED")
                or meta.get("error") == "login_local_timeout"
                else "failed"
            )
        )
        error = (
            None
            if outcome == "succeeded"
            else meta.get("error")
            or (
                code
                if code
                in {
                    "QR_REQUEST_FAILED",
                    "QR_UNAVAILABLE",
                    "QR_EXPIRED",
                    "OAUTH_CLIENT_NOT_CONFIGURED",
                    "OAUTH_CLIENT_INVALID",
                    "LOGIN_ACCESS_DENIED",
                    "LOGIN_STATE_MISMATCH",
                    "LOGIN_PLATFORM_ERROR",
                    "LOGIN_NETWORK_FAILED",
                    "LOGIN_PROTOCOL_ERROR",
                    "LOGIN_LOCAL_TIMEOUT",
                    "NETWORK_RETRYABLE",
                    "RATE_LIMITED",
                    "MID_MISMATCH",
                    "UID_MISMATCH",
                    "IDENTITY_QUERY_FAILED",
                    "CREDENTIAL_INVALID",
                }
                else "login_not_verified"
            )
        )
        self._set(identifier, generation, phase="finished", outcome=outcome, error=error)

    def _recover(self, operation):
        identifier, generation = operation["id"], operation["generation"]
        execution = operation["execution"]
        meta = execution["login_session"]
        if meta.get("owner_active", True) and meta.get("owner") != self.owner:
            import pywintypes
            import win32api
            import win32event
            from upload_platform.infrastructure.windows import process_creation, boot_id

            owner_boot = meta.get("owner_boot", execution.get("boot_id"))
            owner_pid = meta.get("owner_pid", execution.get("coordinator_pid"))
            owner_creation = meta.get("owner_creation", execution.get("coordinator_creation_time"))
            if owner_boot == boot_id() and owner_pid:
                try:
                    handle = win32api.OpenProcess(0x1000 | 0x100000, False, owner_pid)
                except (OSError, pywintypes.error) as exc:
                    if getattr(exc, "winerror", None) != 87:
                        return
                else:
                    try:
                        if (
                            process_creation(handle) == owner_creation
                            and win32event.WaitForSingleObject(handle, 0)
                            != win32event.WAIT_OBJECT_0
                        ):
                            return
                    finally:
                        handle.Close()
        with self.database.transaction() as conn:
            current = db.get(conn, db.account_maintenance, identifier)
            if current["generation"] != generation:
                return
            generation += 1
            import os
            import win32api
            from upload_platform.infrastructure.windows import process_creation, boot_id

            claimed = {
                **current["execution"]["login_session"],
                "owner": self.owner,
                "owner_active": True,
                "owner_pid": os.getpid(),
                "owner_creation": process_creation(win32api.GetCurrentProcess()),
                "owner_boot": boot_id(),
            }
            conn.execute(
                update(db.account_maintenance)
                .where(db.account_maintenance.c.id == identifier)
                .values(
                    generation=generation,
                    execution={**current["execution"], "login_session": claimed},
                )
            )
        try:
            self._set(identifier, generation, phase="recovering")
            if operation["status"] in ("SUCCEEDED", "FAILED"):
                self._finish(identifier, generation)
                return
            proof = execution.get("exit_confirmed", False)
            if not proof:
                proof, _ = stop_verified(execution)
            if not proof:
                raise Problem("maintenance_exit_unconfirmed", "旧登录进程退出尚未确认", 409)
            self._mark_exit(identifier, generation)
            self._finish(identifier, generation)
        except Exception as exc:
            logger.warning(
                "扫码会话恢复失败: session_id=%s detail=%s\n%s",
                identifier,
                format_exception_summary(exc, max_chars=300),
                format_sanitized_traceback(exc),
            )
            self._set(identifier, generation, phase="recovering", error="login_recovery_required")
        finally:
            self._set(identifier, generation, owner_active=False)

    def _consume(self, identifier, generation, line, host, last_seq):
        value = json.loads(line)
        operation = self._operation(identifier)
        if value.get("type") == "account_identified":
            platform = operation.get("platform", "bilibili")
            id_key = "verified_uid" if platform in ("baidu", "gdrive") else "verified_mid"
            if (
                set(value)
                != {"type", "protocol_version", "engine_build_id", "operation_id", id_key}
                or type(value["protocol_version"]) is not int
                or value["protocol_version"] != 1
                or value["operation_id"] != identifier
                or value["engine_build_id"] != operation["execution"]["engine_build_id"]
            ):
                raise ValueError("wrong identity")
            # The durable identity file is verified by Accounts, never accepted from stdout alone.
            self._set(identifier, generation, phase="waiting_for_account")
            while True:
                if (
                    self.stopping.is_set()
                    or self._operation(identifier)["execution"]["login_session"]["cancel_requested"]
                ):
                    return last_seq
                _, answer = self.accounts.identified(identifier, uid())
                if answer["ready"]:
                    host.send(
                        {
                            "type": "maintenance_ready",
                            "operation_id": identifier,
                            id_key: answer[id_key],
                        }
                    )
                    self._set(identifier, generation, phase="verifying_identity")
                    return last_seq
                while self._operation(identifier)["waiting_for_executions"]:
                    if host.exited() and not host.active_count():
                        return last_seq
                    if (
                        self.stopping.wait(0.2)
                        or self._operation(identifier)["execution"]["login_session"][
                            "cancel_requested"
                        ]
                    ):
                        return last_seq
        if "type" not in value:
            # Terminal stdout is only a hint; protected disk evidence controls completion.
            if value.get("outcome") in ("succeeded", "failed") or set(value) == {
                "protocol_version",
                "error",
            }:
                return last_seq
            raise ValueError("invalid message")
        event = LoginEvent.model_validate_json(line)
        if (
            type(value["protocol_version"]) is not int
            or type(value["interaction_version"]) is not int
            or str(event.operation_id) != identifier
            or event.engine_build_id != operation["execution"]["engine_build_id"]
        ):
            raise ValueError("wrong identity")
        if event.seq <= last_seq:
            return last_seq
        if event.seq != last_seq + 1:
            raise ValueError("missing sequence")
        if event.type == "login_qr_ready":
            if (
                operation.get("platform", "bilibili") not in ("bilibili", "baidu")
                or last_seq != 0
                or not event.challenge_id
                or not event.png_base64
                or event.auth_url is not None
                or event.phase is not None
                or event.expiry_source != "local"
                or event.deadline_at is None
                or not time.time() < event.deadline_at <= time.time() + 181
            ):
                raise ValueError("invalid challenge")
            raw = validate_png(event.png_base64)
            with self.lock:
                self.images[identifier] = (str(event.challenge_id), raw, event.deadline_at)
            self._set(
                identifier,
                generation,
                phase="waiting_confirmation",
                challenge_id=str(event.challenge_id),
                deadline_at=event.deadline_at,
            )
        elif event.type == "login_oauth_ready":
            if (
                operation.get("platform") != "gdrive"
                or last_seq != 0
                or not event.challenge_id
                or not event.auth_url
                or event.png_base64 is not None
                or event.phase is not None
                or event.expiry_source != "local"
                or event.deadline_at is None
                or not time.time() < event.deadline_at <= time.time() + 305
            ):
                raise ValueError("invalid oauth challenge")
            gd_cfg = getattr(self.database.config, "gdrive", None)
            allow_fixture = bool(
                gd_cfg is not None
                and gd_cfg.allow_test_engine
                and gd_cfg.build_id.endswith("-fixture")
            )
            validated_url = validate_google_oauth_url(
                event.auth_url, allow_loopback_fixture=allow_fixture
            )
            with self.lock:
                self.oauth_challenges[identifier] = (
                    str(event.challenge_id),
                    validated_url,
                    event.deadline_at,
                )
            self._set(
                identifier,
                generation,
                phase="waiting_confirmation",
                challenge_id=str(event.challenge_id),
                deadline_at=event.deadline_at,
            )
        else:
            if (
                not event.phase
                or event.png_base64 is not None
                or event.auth_url is not None
                or event.challenge_id is not None
                or event.deadline_at is not None
                or event.expiry_source is not None
            ):
                raise ValueError("invalid progress")
            if event.phase != "waiting_confirmation":
                with self.lock:
                    self.images.pop(identifier, None)
                    self.oauth_challenges.pop(identifier, None)
            self._set(identifier, generation, phase=event.phase)
        return event.seq

    def _run(self, identifier):
        host, generation, owned = None, None, False
        try:
            operation = self._operation(identifier)
            if operation["execution"]["login_session"]["outcome"] is not None:
                return
            generation = operation["generation"]
            if operation["status"] != "WAITING":
                self._recover(operation)
                return
            while True:
                if (
                    self.stopping.is_set()
                    or operation["execution"]["login_session"]["cancel_requested"]
                ):
                    self._unstarted(identifier, generation)
                    self._finish(identifier, generation)
                    return
                if not operation["waiting_for_executions"]:
                    try:
                        _, started = self.accounts.start(identifier, uid())
                        break
                    except Problem as exc:
                        if exc.code in ("engine_unavailable", "engine_incompatible"):
                            self._set(identifier, generation, error=exc.code)
                            self._unstarted(identifier, generation)
                            self._finish(identifier, generation)
                            return
                        if exc.code != "maintenance_waiting":
                            raise
                self._set(identifier, generation, phase="waiting_for_executions")
                self.stopping.wait(0.2)
                operation = self._operation(identifier)
            owned = True
            self._set(identifier, generation, phase="starting", owner=self.owner, owner_active=True)

            def persist(value):
                self.accounts.process(
                    identifier,
                    uid(),
                    ProcessIdentity(**{k: value[k] for k in ("pid", "creation_time", "assigned")}),
                )

            try:
                host = JobHost(
                    started["execution"],
                    persist,
                    command=started["command"],
                    output_limit=192 * 1024,
                    output_queue_size=8,
                    classify_start=True,
                    isolation=self.database.config.isolation,
                )
            except ProcessNotStarted as exc:
                error = (
                    "engine_unavailable"
                    if isinstance(exc, EngineImageBusy)
                    else "login_launch_failed"
                )
                self._unstarted(identifier, generation, rejected=error, original=operation)
                self._finish(identifier, generation)
                return
            host.send(
                {
                    **self.accounts.engine_stdin_payload(
                        operation.get("platform", "bilibili"), started["engine_request"]
                    ),
                    "interaction_mode": "machine",
                }
            )
            last_seq = 0
            startup_deadline = time.monotonic() + 75
            while not host.exited() or host.active_count() or not host.messages.empty():
                operation = self._operation(identifier)
                meta = operation["execution"]["login_session"]
                deadline = meta.get("deadline_at")
                timed_out = (last_seq == 0 and time.monotonic() > startup_deadline) or (
                    meta["phase"] == "waiting_confirmation" and deadline and time.time() > deadline
                )
                if host.protocol_overflow:
                    raise ValueError("protocol overflow")
                if self.stopping.is_set() or meta["cancel_requested"] or timed_out:
                    if timed_out:
                        self._set(identifier, generation, error="login_local_timeout")
                    if not host.stop():
                        raise Problem("maintenance_exit_unconfirmed", "登录进程退出未确认", 409)
                    break
                try:
                    line = host.messages.get(timeout=0.1)
                except queue.Empty:
                    continue
                if line is not None:
                    last_seq = self._consume(identifier, generation, line, host, last_seq)
            self._mark_exit(identifier, generation)
            self._finish(identifier, generation)
        except Exception as exc:
            # Never persist/re-raise arbitrary protocol bodies, image bytes or third-party errors.
            logger.warning(
                "扫码会话执行异常: session_id=%s detail=%s\n%s",
                identifier,
                format_exception_summary(exc, max_chars=300),
                format_sanitized_traceback(exc),
            )
            if host is None and not owned:
                try:
                    current = self._operation(identifier)
                    if (
                        current["status"] == "WAITING"
                        and current["execution"]["login_session"]["cancel_requested"]
                    ):
                        self._unstarted(identifier, generation)
                        self._finish(identifier, generation)
                except Exception:
                    pass
            if (
                host is not None
                and self._operation(identifier)["execution"]["login_session"]["phase"]
                != "finalizing"
            ):
                try:
                    if host.stop():
                        self._mark_exit(identifier, generation)
                        self._set(identifier, generation, error="login_interrupted")
                        self._finish(identifier, generation)
                except Exception:
                    pass
            try:
                current = self._operation(identifier)
                if current["execution"]["login_session"]["outcome"] is None:
                    self._set(
                        identifier, generation, phase="recovering", error="login_recovery_required"
                    )
            except Exception:
                pass
        finally:
            if host:
                host.close()
            if owned:
                try:
                    self._set(identifier, generation, owner_active=False)
                except Exception:
                    pass
            with self.lock:
                self.images.pop(identifier, None)
                self.oauth_challenges.pop(identifier, None)
                self.threads.pop(identifier, None)
                if identifier in self.pending_resumes:
                    self.pending_resumes.remove(identifier)
                    self.kick(identifier)
