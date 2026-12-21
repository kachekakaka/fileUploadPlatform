from collections import OrderedDict
from dataclasses import dataclass
from hashlib import blake2b
from pathlib import Path
from threading import Lock
from typing import Annotated, Literal

from pydantic import Field, UUID4, field_validator

from upload_platform.application.contracts import (
    CollectionSummary,
    LocalPath,
    Manifest,
    StrictModel,
    Submission,
    Version,
)
from upload_platform.domain.core import Problem, uid, utc
from upload_platform.infrastructure.files import (
    decode_manifest_text,
    lexical_root,
    parse_yaml,
    read_bounded_bytes,
    root_path,
)


SCOPE = "POST:/submissions"
PREVIEW_TTL = 600
PREVIEW_LIMIT = 256
SourceLabel = Annotated[str, Field(min_length=1, max_length=80)]


class SubmissionPaths(StrictModel):
    manifest_path: LocalPath
    asset_root: LocalPath
    assets_verified: bool = Field(
        default=False,
        description="调用方已自行核验待上传文件时可传 true，受理/预览期跳过逐文件打开检查，仍由 Worker 执行前核验保底",
    )

    @field_validator("manifest_path", "asset_root")
    @classmethod
    def normalize(cls, value):
        return lexical_root(value)


class SubmissionSource(StrictModel):
    application: SourceLabel
    kind: SourceLabel | None = None
    external_reference: Annotated[str, Field(min_length=1, max_length=200)] | None = None


class Immediate(StrictModel):
    type: Literal["immediate"] = "immediate"


class AutomaticSubmission(SubmissionPaths):
    expected_version: Version
    execution: Immediate = Field(default_factory=Immediate)
    source: SubmissionSource | None = None


class ManualSubmission(StrictModel):
    preview_id: Annotated[UUID4, Field(strict=False)]
    execution: Immediate = Field(default_factory=Immediate)
    source: SubmissionSource | None = None


class SubmissionPreview(StrictModel):
    preview_id: str
    work_id: str
    config_version: Version
    expires_at: str
    manifest: Manifest
    warnings: list[str]


class WorkPreview(SubmissionPreview):
    has_enabled_targets: bool


class SubmissionReceipt(StrictModel):
    work_id: str
    task_ids: list[str]
    status: Literal["accepted"]
    config_version: Version
    batch_id: str | None = None
    directory_operation_ids: list[str] | None = None
    owned_task_ids: list[str] | None = None
    referenced_task_ids: list[str] | None = None
    owned_directory_operation_ids: list[str] | None = None
    referenced_directory_operation_ids: list[str] | None = None


class WorkRegistration(StrictModel):
    work_id: str
    config_version: Version


class TaskResult(StrictModel):
    task_id: str
    posting: str
    aid: int | None = None
    bvid: str | None = None
    collection: CollectionSummary | None = None


class DirectoryOperationResult(StrictModel):
    directory_operation_id: str
    remote_path: str
    status: str
    result_source: str | None = None
    remote_fs_id: str | None = None


class SubmissionStatus(StrictModel):
    work_id: str
    tasks: list[TaskResult]
    batch_id: str | None = None
    directory_operations: list[DirectoryOperationResult] | None = None


@dataclass(frozen=True)
class Preview:
    paths: SubmissionPaths
    version: str
    expires: float
    resolved_root: str


def version(content):
    return blake2b(content, digest_size=32).hexdigest()


def local_root(value):
    directory = root_path(value)
    if directory.drive:
        import win32file

        if win32file.GetDriveType(str(directory.anchor)) == 4:  # DRIVE_REMOTE
            raise Problem("invalid_path", "不允许网络驱动器")
    return directory


def _read_submission_bytes(paths, *, max_bytes=None):
    path = Path(paths.manifest_path)
    if path.name != "upload.yaml":
        raise Problem("invalid_path", "配置文件名必须是 upload.yaml")
    manifest_directory = local_root(path.parent)
    asset_root = local_root(paths.asset_root)
    content = read_bounded_bytes(
        manifest_directory, path.name, fixed_root=True, max_bytes=max_bytes
    )
    return content, str(asset_root), version(content)


def read_submission_manifest(paths, expected=None, *, max_bytes=None):
    content, root, revision = _read_submission_bytes(paths, max_bytes=max_bytes)
    if expected is not None and revision != expected:
        raise Problem("version_conflict", "配置版本已变化，请重新预览或更新预期版本", 409)
    manifest = parse_yaml(decode_manifest_text(content))
    return manifest, root, revision


class UnifiedSubmissions:
    def __init__(self, service):
        self.service = service
        self.lock = Lock()
        self.previews = OrderedDict()

    def _prepare_work(
        self,
        paths,
        root,
        manifest,
        *,
        for_registration=False,
        progress=None,
        verify_assets: bool = True,
        verified_assets: dict[str, dict] | None = None,
    ):
        prepared = self.service.prepare_work(
            root,
            manifest,
            fixed_root=True,
            raw_asset_root=paths.asset_root,
            progress=progress,
            verify_assets=verify_assets,
            verified_assets=verified_assets,
        )
        has_targets = bool(prepared["expanded"] or prepared.get("expanded_directories"))
        if not for_registration and not has_targets:
            raise Problem("no_targets", "没有启用的上传目标")
        return prepared

    def prepare(
        self,
        paths,
        expected=None,
        *,
        for_registration=False,
        progress=None,
        verify_assets: bool | None = None,
    ):
        if progress:
            progress("manifest")
        max_bytes = self.service.database.config.max_manifest_bytes
        manifest, root, revision = read_submission_manifest(paths, expected, max_bytes=max_bytes)
        should_verify = (
            (not getattr(paths, "assets_verified", False))
            if verify_assets is None
            else verify_assets
        )
        prepared = self._prepare_work(
            paths,
            root,
            manifest,
            for_registration=for_registration,
            progress=progress,
            verify_assets=should_verify,
        )
        return {
            **prepared,
            "manifest_path": paths.manifest_path,
            "config_version": revision,
        }

    def _issue_preview(self, paths, revision, resolved_root: str):
        identifier = uid()
        stored_paths = SubmissionPaths(
            manifest_path=paths.manifest_path, asset_root=paths.asset_root
        )
        with self.lock:
            expires = self.service.clock() + PREVIEW_TTL
            self.previews[identifier] = Preview(stored_paths, revision, expires, resolved_root)
            if len(self.previews) > PREVIEW_LIMIT:
                self.previews.popitem(last=False)
        return {
            "preview_id": identifier,
            "config_version": revision,
            "warnings": [],
            "expires_at": utc(expires),
        }

    def preview_draft(
        self,
        paths,
        manifest,
        written_bytes,
        *,
        verified_assets: dict[str, dict] | None = None,
        progress=None,
    ):
        """仅供生成私有草稿的本次调用使用：复用同轮已核验素材元数据，避免重复扫盘。"""
        max_bytes = self.service.database.config.max_manifest_bytes
        content, root, revision = _read_submission_bytes(paths, max_bytes=max_bytes)
        if content != written_bytes:
            raise Problem("version_conflict", "草稿已变化，请重新预览", 409)
        prepared = self._prepare_work(
            paths,
            root,
            manifest,
            verified_assets=verified_assets,
            progress=progress,
        )
        return (
            self._issue_preview(paths, revision, prepared["directory"]),
            prepared["expanded"],
            prepared["expanded_directories"],
        )

    def preview(self, paths, *, for_registration=False, progress=None):
        prepared = self.prepare(paths, for_registration=for_registration, progress=progress)
        response = {
            **self._issue_preview(paths, prepared["config_version"], prepared["directory"]),
            "work_id": prepared["manifest"]["work"]["id"],
            "manifest": self.service.public_manifest(prepared["manifest"]),
        }
        if for_registration:
            response["has_enabled_targets"] = bool(
                prepared["expanded"] or prepared.get("expanded_directories")
            )
        return response

    def manual(self, request, *, for_registration=False):
        with self.lock:
            preview = self.previews.get(str(request.preview_id))
        if preview is None or preview.expires <= self.service.clock():
            raise Problem("preview_expired", "预览已失效，请重新预览", 409)
        # 有效 preview_id 在 upload.yaml 版本与 asset_root 未变化时复用预览期文件核验，
        # 仍实时复核 YAML 版本、根目录重解析点、目标账号、引擎能力与台账；执行前由 Worker 兜底。
        prepared = self.prepare(
            preview.paths,
            preview.version,
            for_registration=for_registration,
            verify_assets=False,
        )
        # 核对解析后的素材根目录未被替换（在 file_set 重解析点检查后补充拦截非 file_set 根目录改向）
        if prepared["directory"] != preview.resolved_root:
            raise Problem("invalid_path", "已校验的素材根目录位置已改变")
        return prepared

    def register(self, key, request):
        def prepare():
            value = self.manual(request, for_registration=True)
            value["source"] = (
                request.source.model_dump() if request.source else {"application": "local_import"}
            )
            return value

        def action(conn, prepared):
            self.service.save_work(conn, prepared)
            return {
                "work_id": prepared["manifest"]["work"]["id"],
                "config_version": prepared["config_version"],
            }

        return self.service.mutate("POST:/dashboard/works", key, request, prepare, action, 201)

    def submit(self, key, request):
        def prepare():
            if isinstance(request, ManualSubmission):
                value = self.manual(request)
            else:
                value = self.prepare(request, request.expected_version)
            value["source"] = request.source.model_dump() if request.source else None
            return value

        def action(conn, prepared):
            saved = self.service.submit_prepared(conn, prepared, Submission(), compact=True)
            receipt = {
                "work_id": saved["work_id"],
                "task_ids": [task["task_id"] for task in saved["tasks"]],
                "status": "accepted",
                "config_version": prepared["config_version"],
            }
            if "batch_id" in saved:
                receipt["batch_id"] = saved["batch_id"]
                receipt["directory_operation_ids"] = [
                    d["directory_operation_id"] for d in saved.get("directory_operations", [])
                ]
                receipt["owned_task_ids"] = saved.get("owned_task_ids", [])
                receipt["referenced_task_ids"] = saved.get("referenced_task_ids", [])
                receipt["owned_directory_operation_ids"] = saved.get(
                    "owned_directory_operation_ids", []
                )
                receipt["referenced_directory_operation_ids"] = saved.get(
                    "referenced_directory_operation_ids", []
                )
            return receipt

        return self.service.mutate(SCOPE, key, request, prepare, action, 201)

    def result(self, key):
        with self.service.database.read() as conn:
            record = self.service.receipt_record(conn, SCOPE, key)
        if record is None:
            raise Problem("submission_not_found", "没有找到该请求的受理回执", 404)
        return record["response"]

    def status(self, key):
        from sqlalchemy import select
        from upload_platform.infrastructure import database as db
        from upload_platform.application.collections import attach

        with self.service.database.read() as conn:
            record = self.service.receipt_record(conn, SCOPE, key)
            if record is None:
                raise Problem("submission_not_found", "没有找到该请求的受理回执", 404)
            original = record["response"]
            ids = original["task_ids"]
            dir_ids = original.get("directory_operation_ids")
            tasks = db.many_in(conn, select(db.tasks), db.tasks.c.id, ids) if ids else []
            if tasks:
                attach(conn, tasks)
            by_id = {row["id"]: row for row in tasks}
            receipts = (
                {
                    row["task_id"]: row["evidence"]
                    for row in db.many_in(conn, select(db.receipts), db.receipts.c.task_id, ids)
                }
                if ids
                else {}
            )
            dir_by_id = (
                {
                    row["id"]: row
                    for row in db.many_in(
                        conn,
                        select(db.directory_operations),
                        db.directory_operations.c.id,
                        dir_ids,
                    )
                }
                if dir_ids
                else {}
            )
        results = []
        for task_id in ids:
            task = by_id[task_id]
            proof = receipts.get(task_id)
            evidence = proof if isinstance(proof, dict) else {}
            collection = task.get("collection") or {}
            results.append(
                TaskResult(
                    task_id=task_id,
                    posting=task["status"],
                    aid=collection.get("aid") or evidence.get("aid"),
                    bvid=collection.get("bvid") or evidence.get("bvid"),
                    collection=collection or None,
                )
            )
        dir_results = None
        if dir_ids is not None:
            dir_results = [
                DirectoryOperationResult(
                    directory_operation_id=did,
                    remote_path=dir_by_id[did]["remote_path"],
                    status=dir_by_id[did]["status"],
                    result_source=dir_by_id[did]["result_source"],
                    remote_fs_id=dir_by_id[did]["remote_fs_id"],
                )
                for did in dir_ids
                if did in dir_by_id
            ]
        return SubmissionStatus(
            work_id=original["work_id"],
            tasks=results,
            batch_id=original.get("batch_id"),
            directory_operations=dir_results,
        )
