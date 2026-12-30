"""Google Drive 受监督执行协议 v1：严格校验任务与目录操作的身份、代次、阶段序列与 URL 安全字符串回执证据。"""

import re
from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from upload_platform.application.contracts import StrictModel
from upload_platform.domain.core import Problem

GDRIVE_UID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
GDRIVE_REMOTE_FS_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{3,256}$")
PHASE_DETAIL_KEYS: dict[str, set[str]] = {
    "accepted": {"already_accepted", "op_state"},
    "permitted": set(),
    "uploading_chunks": {"completed_chunks", "total_chunks", "file_size"},
    "create_intent": {"completed_chunks", "total_chunks", "file_size"},
    "mkdir_intent": {"remote_path"},
    "finished": {"outcome", "submission_state"},
}


def validate_gdrive_receipt(
    receipt: dict,
    *,
    owner_kind: str,
    operation_id: str,
    expected_uid: str,
    remote_path: str | None = None,
) -> None:
    if not isinstance(receipt, dict):
        raise ValueError("Google Drive 成功回执必须是对象")
    if receipt.get("platform") not in (None, "gdrive"):
        raise ValueError("回执 platform 与 Google Drive 不符")
    if receipt.get("owner_kind") != owner_kind:
        raise ValueError("回执 owner_kind 与本次操作不符")
    if receipt.get("operation_id") != operation_id:
        raise ValueError("回执 operation_id 与本次操作不符")
    if receipt.get("verified_uid") != expected_uid:
        raise ValueError("回执账号标识与预期账号不符")
    fs_id = receipt.get("remote_fs_id")
    if (
        not isinstance(fs_id, str)
        or fs_id == "root"
        or not GDRIVE_REMOTE_FS_ID_PATTERN.fullmatch(fs_id)
    ):
        raise ValueError("回执 remote_fs_id 必须为合法 Google Drive 对象 ID")
    rc_path = receipt.get("remote_path")
    if not isinstance(rc_path, str) or not rc_path.startswith("/"):
        raise ValueError("回执缺少合法 remote_path")
    if remote_path is not None and rc_path != remote_path:
        raise ValueError("回执 remote_path 与冻结目标路径不符")
    if owner_kind == "directory_operation":
        if receipt.get("result_source") not in ("created", "already_exists_dir"):
            raise ValueError("目录成功回执缺少明确来源（created / already_exists_dir）")
    else:
        if receipt.get("source") not in ("zero_byte_create", "resumable_commit", "remote_verified"):
            raise ValueError(
                "文件成功回执缺少可靠来源（zero_byte_create / resumable_commit / remote_verified）"
            )
        size = receipt.get("size")
        if type(size) is not int or size < 0:
            raise ValueError("文件成功回执缺少合法非负整数 size")


class GDriveIdentity(StrictModel):
    protocol_version: Literal[1]
    platform: Literal["gdrive"]
    owner_kind: Literal["task", "directory_operation"]
    owner_id: str
    attempt_id: str
    execution_id: str
    generation: int = Field(ge=1)
    operation_id: str
    expected_uid: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")

    @field_validator("protocol_version", "generation", mode="before")
    @classmethod
    def exact_int(cls, value):
        if type(value) is not int:
            raise ValueError("协议版本与代次必须是整数")
        return value

    @field_validator("owner_id", "attempt_id", "execution_id", "operation_id")
    @classmethod
    def uuid_string(cls, value):
        if str(UUID(value)) != value:
            raise ValueError("执行标识必须是规范小写 UUID")
        return value


class GDriveMessage(StrictModel):
    identity: GDriveIdentity
    engine_build_id: str
    type: Literal["hello", "progress", "result"]
    sequence: int = Field(ge=0)
    phase: (
        Literal[
            "accepted",
            "permitted",
            "uploading_chunks",
            "create_intent",
            "mkdir_intent",
            "finished",
        ]
        | None
    ) = None
    at: float | None = None
    details: dict | None = None
    result_path: str | None = None

    @field_validator("sequence", mode="before")
    @classmethod
    def exact_sequence(cls, value):
        if type(value) is not int:
            raise ValueError("消息序号必须是整数")
        return value

    @model_validator(mode="after")
    def shape(self):
        if self.type == "hello" and (
            self.sequence != 0
            or self.phase is not None
            or self.details is not None
            or self.result_path is not None
        ):
            raise ValueError("握手消息不能携带阶段或结果字段")
        if self.type == "progress":
            if (
                self.sequence < 1
                or self.phase is None
                or self.at is None
                or self.details is None
                or self.result_path is not None
            ):
                raise ValueError("进度消息缺少必要字段")
            allowed_keys = PHASE_DETAIL_KEYS[self.phase]
            if not set(self.details).issubset(allowed_keys):
                raise ValueError("进度消息详情包含未允许字段")
        if self.type == "result" and (
            self.sequence < 2
            or self.result_path is None
            or self.phase is not None
            or self.details is not None
        ):
            raise ValueError("结果通知缺少必要字段")
        return self


class GDriveEngineError(StrictModel):
    code: str = Field(pattern=r"^[A-Z][A-Z0-9_]{0,63}$")
    message: str = ""


class GDriveResult(StrictModel):
    identity: GDriveIdentity
    engine_build_id: str
    type: Literal["result"]
    sequence: int = Field(ge=2)
    verified_uid: str | None = None
    outcome: Literal["succeeded", "retryable", "permanent", "cancelled", "uncertain"]
    submission_state: Literal[
        "not_started",
        "not_submitted",
        "accepted",
        "unknown",
    ]
    error: GDriveEngineError | None = None
    receipt: dict | None = None
    history: list[GDriveMessage] = Field(min_length=1, max_length=10000)

    @field_validator("sequence", mode="before")
    @classmethod
    def exact_sequence(cls, value):
        if type(value) is not int:
            raise ValueError("结果序号必须是整数")
        return value

    @model_validator(mode="after")
    def reliable_evidence(self):
        for index, event in enumerate(self.history, 1):
            if (
                event.type != "progress"
                or event.sequence != index
                or event.identity != self.identity
                or event.engine_build_id != self.engine_build_id
            ):
                raise ValueError("执行历史身份或序号不一致")
        if self.history[-1].phase != "finished" or self.sequence != len(self.history) + 1:
            raise ValueError("缺少完整 finished 封存记录")
        if self.history[-1].details != {
            "outcome": self.outcome,
            "submission_state": self.submission_state,
        }:
            raise ValueError("封存结论与顶层字段不一致")
        if self.verified_uid is not None and self.verified_uid != self.identity.expected_uid:
            raise ValueError("结果账号标识与预期绑定账号不一致")

        if self.outcome == "succeeded":
            if (
                self.submission_state != "accepted"
                or self.error is not None
                or not isinstance(self.receipt, dict)
            ):
                raise ValueError("成功结果必须满足 submission_state=accepted 且携带有效回执")
            if self.verified_uid != self.identity.expected_uid:
                raise ValueError("成功结果缺少已核验账号标识")
            validate_gdrive_receipt(
                self.receipt,
                owner_kind=self.identity.owner_kind,
                operation_id=self.identity.operation_id,
                expected_uid=self.identity.expected_uid,
            )
        elif self.outcome == "uncertain":
            if self.submission_state != "unknown" or self.receipt is not None or self.error is None:
                raise ValueError("uncertain 必须对应 submission_state=unknown 且携带错误码")
        elif self.outcome == "cancelled":
            if self.receipt is not None or self.submission_state not in (
                "not_started",
                "not_submitted",
            ):
                raise ValueError("取消结论与提交状态矛盾")
        else:
            if (
                self.receipt is not None
                or self.error is None
                or self.submission_state not in ("not_started", "not_submitted")
            ):
                raise ValueError("失败结论必须提供错误码、不得携带回执且提交状态必须明确未提交")
        return self


def identity(owner_kind: str, attempt: dict, operation_id: str) -> dict:
    owner_id = attempt["task_id"] if owner_kind == "task" else attempt["operation_id"]
    return {
        "protocol_version": 1,
        "platform": "gdrive",
        "owner_kind": owner_kind,
        "owner_id": owner_id,
        "attempt_id": attempt["id"],
        "execution_id": attempt["execution_id"],
        "generation": attempt["fence"],
        "operation_id": operation_id,
        "expected_uid": attempt["execution"]["expected_uid"],
    }


def verify_identity(message, owner_kind: str, attempt: dict, operation_id: str) -> None:
    if (
        message.identity.model_dump() != identity(owner_kind, attempt, operation_id)
        or message.engine_build_id != attempt["execution"]["engine_build_id"]
    ):
        raise Problem(
            "invalid_host_identity", "Google Drive 引擎消息身份、账号标识或构建版本不符", 409
        )


def verify_result(value: dict, owner_kind: str, attempt: dict, operation_id: str) -> GDriveResult:
    parsed = GDriveResult.model_validate(value)
    verify_identity(parsed, owner_kind, attempt, operation_id)
    if parsed.sequence < attempt["host_sequence"]:
        raise Problem("invalid_result", "Google Drive 引擎结果序号已过期", 409)
    if (
        parsed.outcome in ("succeeded", "uncertain")
        or parsed.submission_state in ("accepted", "unknown")
    ) and attempt.get("permission_at") is None:
        raise Problem("invalid_result", "未授予执行许可不得产出成功或未知提交结果", 409)
    if parsed.outcome == "succeeded":
        try:
            validate_gdrive_receipt(
                parsed.receipt,
                owner_kind=owner_kind,
                operation_id=operation_id,
                expected_uid=attempt["execution"]["expected_uid"],
                remote_path=attempt["execution"].get("remote_path"),
            )
        except ValueError as exc:
            raise Problem("invalid_result", str(exc), 409) from exc
    for event in attempt["execution"].get("observed_events", {}).values():
        sequence = event["sequence"]
        if sequence > len(parsed.history) or parsed.history[sequence - 1].model_dump(
            exclude_none=False
        ) != GDriveMessage.model_validate(event).model_dump(exclude_none=False):
            raise Problem("invalid_result", "同序号 Google Drive 阶段证据冲突", 409)
    return parsed
