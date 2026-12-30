"""网页手动上传草稿服务：在平台私有目录生成规范化 v2 清单并接入统一 preview/submissions 链路，不向用户原目录写入 upload.yaml。"""

from hashlib import blake2b
import json
import os
from pathlib import Path
import stat
from uuid import UUID

from pydantic import Field
from sqlalchemy import select
import yaml

from upload_platform.application import manifest as manifest_mod
from upload_platform.application.contracts import (
    GDriveOptions,
    LocalPath,
    StrictModel,
    normalize_cloud_remote_path,
)
from upload_platform.application.submissions import SubmissionPaths, local_root
from upload_platform.domain.core import Problem, uid
from upload_platform.infrastructure import database as db
from upload_platform.infrastructure.files import (
    atomic_write,
    is_reparse_point,
    is_reparse_stat,
    lexical_root,
    reject_reparse_root,
    relative_path,
    write_json,
)

MAX_DRAFT_ENTRIES = 5000


class DraftBuildRequest(StrictModel):
    draft_id: str | None = None
    title: str | None = Field(default=None, max_length=200)
    account_id: str
    remote_directory: str
    remote_directory_id: str | None = None
    paths: list[LocalPath] = Field(min_length=1, max_length=500)
    keep_top_directory: bool = True


class DraftFileItem(StrictModel):
    asset_id: str
    relative_path: str
    remote_path: str
    size: int
    is_zero_byte: bool


class DraftDirectoryItem(StrictModel):
    directory_id: str
    relative_path: str
    remote_path: str
    is_empty: bool


class DraftSummary(StrictModel):
    file_count: int
    directory_count: int
    empty_directory_count: int
    zero_byte_count: int
    total_bytes: int


class DraftPreviewResponse(StrictModel):
    draft_id: str
    work_id: str
    preview_id: str
    config_version: str
    expires_at: str
    asset_root: str
    remote_directory: str
    remote_directory_id: str | None = None
    account_id: str
    summary: DraftSummary
    files: list[DraftFileItem]
    directories: list[DraftDirectoryItem]
    warnings: list[str]


def _stable_id(prefix: str, rel: str) -> str:
    digest = blake2b(rel.casefold().encode("utf-8"), digest_size=8).hexdigest()
    return f"{prefix}_{digest}"


class BaiduUploadDrafts:
    def __init__(self, service, submissions):
        self.service = service
        self.submissions = submissions
        self.database = service.database
        self.config = service.database.config

    def _resolve_draft_identity(self, requested_draft_id: str | None) -> tuple[str, str]:
        if requested_draft_id is None:
            return uid(), uid()
        try:
            normalized_id = str(UUID(requested_draft_id))
        except (ValueError, TypeError, AttributeError) as exc:
            raise Problem("invalid_draft_id", "草稿编号必须是合法 UUID", 400) from exc
        meta_path = self.config.data_dir / "drafts" / normalized_id / "draft.json"
        if not meta_path.is_file():
            raise Problem("draft_not_found", "指定的上传草稿不存在，请新建草稿", 404)
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            work_id = str(UUID(meta["work_id"]))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise Problem("draft_corrupted", "上传草稿元数据损坏，请新建草稿", 409) from exc
        # 已提交登记到 db.works 的草稿严禁原地覆写，自动派生新草稿编号以保护历史批次及定向重提隔离！
        with self.database.read() as conn:
            existing_work = db.one(conn, select(db.works.c.id).where(db.works.c.id == work_id))
        if existing_work is not None:
            return uid(), uid()
        return normalized_id, work_id

    def build_and_preview(self, body: DraftBuildRequest, *, progress=None) -> DraftPreviewResponse:
        # 本地建单保留手动停用检查。自动阻塞在领取和远端浏览时生效。
        with self.database.read() as conn:
            account = db.get(conn, db.accounts, body.account_id)
        platform = account["platform"]
        if platform not in ("baidu", "gdrive"):
            raise Problem(
                "invalid_account", "手动文件集草稿当前仅支持百度网盘与 Google Drive 账号", 409
            )
        platform_label = "Google Drive" if platform == "gdrive" else "百度网盘"
        if not account["enabled"]:
            raise Problem("account_disabled", f"目标{platform_label}账号已停用，请先启用", 409)

        try:
            remote_dir = normalize_cloud_remote_path(body.remote_directory)
        except ValueError as exc:
            raise Problem("invalid_path", str(exc)) from exc

        clean_remote_dir_id: str | None = None
        if body.remote_directory_id is not None:
            if platform != "gdrive":
                raise Problem(
                    "invalid_request", "remote_directory_id 仅适用于 Google Drive 上传草稿"
                )
            try:
                validated_opts = GDriveOptions(
                    remote_directory=remote_dir,
                    remote_directory_id=body.remote_directory_id,
                )
                clean_remote_dir_id = validated_opts.remote_directory_id
            except ValueError as exc:
                raise Problem("invalid_path", str(exc)) from exc

        # 2. 校验每个显式本地输入：拒绝重复/父子重叠、网络盘、磁盘根目录及任何符号链接/目录联接/重解析点
        normalized_inputs: list[tuple[Path, bool, str]] = []  # (resolved_path, is_dir, norm_lower)
        seen_inputs: set[str] = set()
        # 多选文件时可能完全不走 scandir，初检所选路径时也能报告进展。
        found = len(body.paths) if len(body.paths) > 1 else 0
        checked = 0
        for raw in body.paths:
            norm_str = lexical_root(raw)
            if norm_str in seen_inputs:
                raise Problem(
                    "duplicate_source_file",
                    f"输入列表包含重复路径，请移除重复项: {raw}",
                    details={"path": raw},
                )
            seen_inputs.add(norm_str)
            reject_reparse_root(norm_str)
            raw_candidate = Path(os.path.normpath(raw))
            if raw_candidate.parent == raw_candidate:
                raise Problem(
                    "invalid_path", "不允许直接上传整个磁盘根目录，请选择具体文件或文件夹"
                )
            local_root(str(raw_candidate.parent))
            try:
                st = raw_candidate.lstat()
            except OSError as exc:
                raise Problem(
                    "invalid_path",
                    f"路径不存在或不可访问: {raw}",
                    details={"path": raw},
                ) from exc
            if is_reparse_point(raw_candidate):
                raise Problem(
                    "unsupported_reparse_point",
                    "不支持上传符号链接、目录联接或重解析点",
                    details={"path": raw},
                )
            try:
                candidate = raw_candidate.resolve(strict=True)
            except (OSError, RuntimeError) as exc:
                raise Problem(
                    "invalid_path",
                    f"路径不存在或不可访问: {raw}",
                    details={"path": raw},
                ) from exc
            if stat.S_ISDIR(st.st_mode):
                normalized_inputs.append((candidate, True, norm_str))
            elif stat.S_ISREG(st.st_mode):
                normalized_inputs.append((candidate, False, norm_str))
            else:
                raise Problem(
                    "invalid_path",
                    f"仅支持普通文件或本地文件夹: {raw}",
                    details={"path": raw},
                )
            if progress and found:
                checked += 1
                progress("scan", found=found, done=checked)

        # 显式拒绝父子目录重叠（例如同时选中 项目A 与 项目A\说明.txt 或 项目A\子目录）
        dir_prefixes = [
            norm.rstrip("\\/") + "\\" for _, is_dir, norm in normalized_inputs if is_dir
        ]
        for candidate, _, norm_str in normalized_inputs:
            for prefix in dir_prefixes:
                if norm_str.startswith(prefix):
                    raise Problem(
                        "duplicate_source_file",
                        f"所选路径与已选父文件夹重叠，请勿重复选择: {candidate}",
                        details={"path": str(candidate)},
                    )

        if not body.keep_top_directory and (
            len(normalized_inputs) != 1 or not normalized_inputs[0][1]
        ):
            raise Problem(
                "invalid_request",
                "仅当单独选择一个本地文件夹时，才支持取消“保留顶层文件夹名”",
            )

        anchors = [
            str(candidate)
            if (is_dir and not body.keep_top_directory and len(normalized_inputs) == 1)
            else str(candidate.parent)
            for candidate, is_dir, _ in normalized_inputs
        ]
        try:
            common_root_str = os.path.commonpath(anchors)
        except ValueError as exc:
            raise Problem(
                "cross_drive_selection",
                "同一次上传草稿选择的本地文件必须位于同一个磁盘盘符下",
            ) from exc
        asset_root = local_root(common_root_str)
        reject_reparse_root(str(asset_root))

        # 3. 单遍遍历目录树并完成文件句柄校验（仅读取元信息，绝不读取文件内容字节，不计算任何文件哈希）
        file_paths: set[str] = set()
        dirs_set: set[str] = set()
        dirs_with_children: set[str] = set()
        verified_dirs: set[Path] = {asset_root}
        verified_assets: dict[str, dict] = {}
        total_entries = 0

        def enforce_limit(count: int) -> None:
            if count > MAX_DRAFT_ENTRIES:
                raise Problem(
                    "draft_too_large",
                    f"单次手动上传草稿最多包含 {MAX_DRAFT_ENTRIES} 个文件与目录，请分批上传",
                )

        def check_entry_limit() -> None:
            nonlocal total_entries
            total_entries += 1
            enforce_limit(total_entries)

        def ensure_ancestors(rel: str) -> None:
            """确保跨子目录多选时的每一级中间祖先目录均被显式纳入 dirs_set，满足 FileSetUnit 树校验。"""
            parts = rel.split("/")
            for i in range(1, len(parts)):
                ancestor = "/".join(parts[:i])
                dirs_with_children.add(ancestor)
                if ancestor not in dirs_set:
                    check_entry_limit()
                    dirs_set.add(ancestor)

        def add_file(path: Path) -> None:
            rel = relative_path(os.path.relpath(str(path), str(asset_root)))
            ensure_ancestors(rel)
            if rel not in file_paths:
                check_entry_limit()
                file_paths.add(rel)
                # 经 manifest 模块统一文件句柄核验入口读取元信息，保持单遍校验与 E2E 进度钩子一致
                verified_assets[rel] = manifest_mod.asset_info_at(
                    asset_root, rel, verified_dirs=verified_dirs
                )

        def walk_dir(current_dir: Path) -> None:
            nonlocal found, checked
            try:
                rel_dir_raw = os.path.relpath(str(current_dir), str(asset_root))
            except ValueError as exc:
                raise Problem("invalid_path", "无法计算相对路径") from exc
            if rel_dir_raw != ".":
                rel_dir = relative_path(rel_dir_raw)
                ensure_ancestors(rel_dir)
                if rel_dir not in dirs_set:
                    check_entry_limit()
                    dirs_set.add(rel_dir)
            try:
                with os.scandir(current_dir) as entries:
                    sorted_entries = []
                    for entry in entries:
                        sorted_entries.append(entry)
                        # 同层的每个直接子项至少占一个位置，不把尚未处理的父层重复计入。
                        enforce_limit(total_entries + len(sorted_entries))
                        if progress:
                            found += 1
                            progress("scan", found=found, done=checked)
                sorted_entries.sort(key=lambda e: e.name.casefold())
            except OSError as exc:
                raise Problem(
                    "invalid_path",
                    f"无法读取本地文件夹内容: {current_dir}",
                    details={"path": str(current_dir)},
                ) from exc
            verified_dirs.add(current_dir)
            for entry in sorted_entries:
                entry_path = Path(entry.path)
                try:
                    entry_stat = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    raise Problem(
                        "invalid_path",
                        f"无法读取文件系统条目属性: {entry_path}",
                        details={"path": str(entry_path)},
                    ) from exc
                if is_reparse_stat(entry_stat):
                    raise Problem(
                        "unsupported_reparse_point",
                        f"检测到符号链接、目录联接或重解析点，已拒绝: {entry_path}",
                        details={"path": str(entry_path)},
                    )
                is_sub_dir = stat.S_ISDIR(entry_stat.st_mode)
                is_sub_file = stat.S_ISREG(entry_stat.st_mode)
                if not (is_sub_dir or is_sub_file):
                    raise Problem(
                        "invalid_path",
                        f"不支持特殊文件系统对象: {entry_path}",
                        details={"path": str(entry_path)},
                    )
                if is_sub_dir:
                    if progress:
                        checked += 1
                        progress("scan", found=found, done=checked)
                    walk_dir(entry_path)
                else:
                    add_file(entry_path)
                    if progress:
                        checked += 1
                        progress("scan", found=found, done=checked)

        direct_file_total = sum(1 for _, is_dir, _ in normalized_inputs if not is_dir)
        direct_file_done = 0
        for item_path, is_dir, _ in normalized_inputs:
            if is_dir:
                walk_dir(item_path)
            else:
                add_file(item_path)
                direct_file_done += 1
                if progress and direct_file_total > 1:
                    progress("files", done=direct_file_done, total=direct_file_total)

        if not file_paths and not dirs_set:
            raise Problem("invalid_manifest", "所选范围内没有可上传的文件或空目录")

        # 4. 生成确定性逻辑 ID 与完整 v2 manifest，仅写入平台私有 drafts/{draft_id}/upload.yaml
        if progress:
            progress("manifest")
        draft_id, work_id = self._resolve_draft_identity(body.draft_id)
        manifest_files = []
        unit_files = []
        for rel in sorted(file_paths, key=str.casefold):
            asset_id = _stable_id("f", rel)
            manifest_files.append({"id": asset_id, "path": rel})
            unit_files.append({"asset": asset_id, "relative_path": rel})

        unit_dirs = [
            {"id": _stable_id("d", rel), "relative_path": rel}
            for rel in sorted(dirs_set, key=lambda item: (item.count("/"), item.casefold()))
        ]

        default_title = (
            body.title.strip()
            if body.title and body.title.strip()
            else (
                normalized_inputs[0][0].name
                if len(normalized_inputs) == 1
                else f"{normalized_inputs[0][0].name} 等 {len(normalized_inputs)} 项"
            )
        )
        target_options: dict = {
            "remote_directory": remote_dir,
            "conflict_policy": "fail",
        }
        if platform == "gdrive" and clean_remote_dir_id is not None:
            target_options["remote_directory_id"] = clean_remote_dir_id

        manifest = {
            "version": 2,
            "work": {"id": work_id, "ready": True, "title": default_title},
            "assets": {"files": manifest_files},
            "upload_units": [
                {
                    "id": f"{platform}_manual",
                    "mode": "file_set",
                    "files": unit_files,
                    "directories": unit_dirs,
                    "targets": [
                        {
                            "platform": platform,
                            "account": account["id"],
                            "enabled": True,
                            "options": target_options,
                        }
                    ],
                }
            ],
        }

        draft_dir = self.config.data_dir / "drafts" / draft_id
        draft_dir.mkdir(parents=True, exist_ok=True)
        manifest_path = draft_dir / "upload.yaml"
        text = yaml.safe_dump(manifest, allow_unicode=True, sort_keys=False)
        if progress:
            progress("manifest")
        atomic_write(manifest_path, text)
        write_json(
            draft_dir / "draft.json",
            {
                "draft_id": draft_id,
                "work_id": work_id,
                "platform": platform,
                "account_id": account["id"],
                "remote_directory": remote_dir,
                **({"remote_directory_id": clean_remote_dir_id} if clean_remote_dir_id else {}),
                "asset_root": str(asset_root),
                "paths": [str(p) for p, _, _ in normalized_inputs],
                "keep_top_directory": body.keep_top_directory,
                "updated_at": self.service.clock(),
            },
        )

        # 5. 本地名称与顺序沿用原选区，复用本轮已核验文件元数据完成统一校验与预览签发。
        unified, expanded, directories = self.submissions.preview_draft(
            SubmissionPaths(manifest_path=str(manifest_path), asset_root=str(asset_root)),
            manifest,
            text.encode("utf-8"),
            verified_assets=verified_assets,
            progress=progress,
        )
        by_asset = {item["item_key"]: item for item in expanded}
        preview_files = []
        for asset in manifest_files:
            item = by_asset[asset["id"]]
            preview_files.append(
                DraftFileItem(
                    asset_id=asset["id"],
                    relative_path=asset["path"],
                    remote_path=item["remote_path"],
                    size=item["size"],
                    is_zero_byte=item["size"] == 0,
                )
            )
        remote_dirs = {d["directory_logical_id"]: d["remote_path"] for d in directories}
        preview_dirs = [
            DraftDirectoryItem(
                directory_id=d["id"],
                relative_path=d["relative_path"],
                remote_path=remote_dirs[d["id"]],
                is_empty=d["relative_path"] not in dirs_with_children,
            )
            for d in unit_dirs
        ]
        summary = DraftSummary(
            file_count=len(preview_files),
            directory_count=len(preview_dirs),
            empty_directory_count=sum(1 for d in preview_dirs if d.is_empty),
            zero_byte_count=sum(1 for f in preview_files if f.is_zero_byte),
            total_bytes=sum(f.size for f in preview_files),
        )
        warnings = list(unified["warnings"])
        if summary.empty_directory_count:
            warnings.append(
                f"包含 {summary.empty_directory_count} 个空目录，将在 {platform_label} 按原层级创建保留"
                if platform == "gdrive"
                else f"包含 {summary.empty_directory_count} 个空目录，将在百度网盘按原层级创建保留"
            )
        if summary.zero_byte_count:
            warnings.append(f"包含 {summary.zero_byte_count} 个 0 字节文件，将按空文件协议创建")

        return DraftPreviewResponse(
            draft_id=draft_id,
            work_id=work_id,
            preview_id=unified["preview_id"],
            config_version=unified["config_version"],
            expires_at=unified["expires_at"],
            asset_root=str(asset_root),
            remote_directory=remote_dir,
            remote_directory_id=clean_remote_dir_id,
            account_id=account["id"],
            summary=summary,
            files=preview_files,
            directories=preview_dirs,
            warnings=warnings,
        )


CloudUploadDrafts = BaiduUploadDrafts
