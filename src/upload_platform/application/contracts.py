from typing import Annotated, Literal
import unicodedata
from uuid import UUID
import re

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from upload_platform.domain.core import timestamp, utc
from upload_platform.infrastructure.files import lexical_root, relative_path


Version = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
LocalPath = Annotated[str, Field(min_length=1, max_length=32767)]
BAIDU_ILLEGAL_CHARS = frozenset('/\\:*?"<>|')
RESERVED_DIRECTORY_LOGICAL_ID = "__target_root__"
GDRIVE_FOLDER_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{3,256}$")


def validate_baidu_segment(segment: str) -> str:
    """校验并按 NFC 规范化单个百度网盘路径段（与 Rust 引擎规则一致）。"""
    normalized = unicodedata.normalize("NFC", segment)
    if not normalized or normalized in (".", ".."):
        raise ValueError(f"网盘路径包含非法段: '{segment}'")
    if len(normalized.encode("utf-16-le")) // 2 > 255:
        raise ValueError(f"网盘路径段超过 255 字符上限: {segment}")
    if any(ch in BAIDU_ILLEGAL_CHARS for ch in normalized):
        raise ValueError(f"网盘路径段包含非法字符: {segment}")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in normalized):
        raise ValueError(f"网盘路径段包含控制字符: {segment}")
    return normalized


def normalize_baidu_remote_path(raw: str) -> str:
    """校验并规范化百度网盘远端绝对路径（必须以 / 开头，禁止穿越、多余斜杠、首尾空白与非法字符）。"""
    if not isinstance(raw, str):
        raise ValueError("网盘路径必须为字符串")
    if not raw or raw != raw.strip():
        raise ValueError("网盘路径不能为空或包含首尾空白")
    if not raw.startswith("/"):
        raise ValueError("网盘路径必须以 / 开头")
    if "\\" in raw or "\x00" in raw or "//" in raw:
        raise ValueError("网盘路径不能包含反斜杠、空字节或连续斜杠")
    if raw == "/":
        return "/"
    clean = raw[:-1] if raw.endswith("/") else raw
    segments = [validate_baidu_segment(seg) for seg in clean.split("/")[1:]]
    return "/" + "/".join(segments)


normalize_cloud_remote_path = normalize_baidu_remote_path


def normalize_file_set_relative_path(raw: str) -> str:
    """校验并规范化 file_set 内部相对路径，同时满足本机与百度路径段规则。"""
    if not isinstance(raw, str):
        raise ValueError("相对路径必须为字符串")
    # relative_path 拒绝穿越、盘符、尾随空格/点与空段，再套用百度单段限制
    try:
        safe = relative_path(raw)
    except Exception as exc:
        raise ValueError(str(exc)) from exc
    return "/".join(validate_baidu_segment(seg) for seg in safe.split("/"))


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Metadata(StrictModel):
    title: str = Field(default=None, min_length=1)
    description: str | None = None
    tags: list[str] | None = None
    cover: str | None = None

    @field_validator("title")
    @classmethod
    def title_not_empty(cls, value):
        if value is None or not value.strip():
            raise ValueError("显式标题不能为空")
        return value

    @field_validator("cover")
    @classmethod
    def cover_not_empty(cls, value):
        if value is not None and not value.strip():
            raise ValueError("封面引用不能为空字符串")
        return value

    @field_validator("description")
    @classmethod
    def clear_description(cls, value):
        return value or ""

    @field_validator("tags")
    @classmethod
    def clear_tags(cls, value):
        return value or []


class WorkMetadata(Metadata):
    id: str
    ready: bool = False
    collection_name: str = Field(default=None, min_length=1)

    @field_validator("collection_name")
    @classmethod
    def nonblank_collection(cls, value):
        if not value.strip():
            raise ValueError("合集名称不能为空白")
        return value

    @field_validator("id")
    @classmethod
    def valid_uuid(cls, value):
        return str(UUID(value))


class Asset(StrictModel):
    id: str = Field(min_length=1)
    path: str = Field(min_length=1)


class Video(Asset):
    subtitles: list[str] = Field(default_factory=list)
    metadata: Metadata = Field(default_factory=Metadata)


class Subtitle(Asset):
    language: str = Field(min_length=1)


class Assets(StrictModel):
    videos: list[Video] = Field(default_factory=list)
    covers: list[Asset] = Field(default_factory=list)
    subtitles: list[Subtitle] = Field(default_factory=list)
    files: list[Asset] = Field(default_factory=list)


class FakeOptions(StrictModel):
    scenario: Literal[
        "success",
        "retryable",
        "permanent",
        "crash",
        "cancel_safe",
        "cancel_uncertain",
        "invalid_result",
        "late_result",
        "child",
        "hang",
        "no_handshake",
        "crash_before_go",
    ] = "success"
    duration_seconds: float = Field(default=0.2, ge=0, le=300)
    failures_before_success: int = Field(default=0, ge=0)


class FakeTarget(StrictModel):
    platform: Literal["fake"] = "fake"
    account: str = "fake-default"
    enabled: bool = True
    options: FakeOptions = Field(default_factory=FakeOptions)


class BilibiliOptions(StrictModel):
    category_id: int = Field(ge=1, le=65535)
    copyright: Literal[1, 2]
    source: str = ""
    publish_mode: Literal["public", "self_only"]
    hide_in_space: bool = False

    @field_validator("copyright", mode="before")
    @classmethod
    def integer_copyright(cls, value):
        if type(value) is not int:
            raise ValueError("copyright 必须为整数")
        return value

    @model_validator(mode="after")
    def explicit_source(self):
        if (self.copyright == 2) != bool(self.source.strip()):
            raise ValueError("转载必须填写来源，自制不能混入转载来源")
        return self


class BilibiliTarget(StrictModel):
    platform: Literal["bilibili"]
    account: str = Field(min_length=1)
    enabled: bool = True
    options: BilibiliOptions


class BaiduOptions(StrictModel):
    remote_directory: str = Field(min_length=1)
    conflict_policy: Literal["fail"] = "fail"

    @field_validator("remote_directory")
    @classmethod
    def valid_remote_directory(cls, value):
        return normalize_baidu_remote_path(value)


class BaiduTarget(StrictModel):
    platform: Literal["baidu"]
    account: str = Field(min_length=1)
    enabled: bool = True
    options: BaiduOptions


class GDriveOptions(StrictModel):
    remote_directory: str = Field(min_length=1)
    remote_directory_id: str | None = None
    conflict_policy: Literal["fail"] = "fail"

    @field_validator("remote_directory")
    @classmethod
    def valid_remote_directory(cls, value):
        return normalize_cloud_remote_path(value)

    @field_validator("remote_directory_id")
    @classmethod
    def valid_remote_directory_id(cls, value):
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned or not GDRIVE_FOLDER_ID_PATTERN.fullmatch(cleaned):
            raise ValueError("Google Drive 远端目录 ID 格式非法")
        return cleaned

    @model_validator(mode="after")
    def match_root_and_folder_id(self):
        if self.remote_directory == "/" and self.remote_directory_id not in (None, "root"):
            raise ValueError("目标路径为根目录 / 时，remote_directory_id 只能省略或为 root")
        if self.remote_directory != "/" and self.remote_directory_id == "root":
            raise ValueError("目标路径非根目录时，remote_directory_id 不能为 root")
        return self


class GDriveTarget(StrictModel):
    platform: Literal["gdrive"]
    account: str = Field(min_length=1)
    enabled: bool = True
    options: GDriveOptions


Target = Annotated[FakeTarget | BilibiliTarget, Field(discriminator="platform")]
FileSetTarget = Annotated[BaiduTarget | GDriveTarget, Field(discriminator="platform")]


class FileEntry(StrictModel):
    asset: str = Field(min_length=1)
    relative_path: str = Field(min_length=1)

    @field_validator("relative_path")
    @classmethod
    def valid_relative_path(cls, value):
        return normalize_file_set_relative_path(value)


class DirectoryEntry(StrictModel):
    id: str = Field(min_length=1)
    relative_path: str = Field(min_length=1)

    @field_validator("id")
    @classmethod
    def valid_id(cls, value):
        if not value.strip() or value == RESERVED_DIRECTORY_LOGICAL_ID:
            raise ValueError("目录逻辑 ID 不能为空或使用系统保留值")
        return value

    @field_validator("relative_path")
    @classmethod
    def valid_relative_path(cls, value):
        return normalize_file_set_relative_path(value)


class Unit(StrictModel):
    id: str = Field(min_length=1)
    mode: Literal["multipart", "independent"]
    metadata_overrides: Metadata = Field(default_factory=Metadata)
    videos: list[str] = Field(min_length=1)
    targets: list[Target] = Field(default_factory=list)

    @field_validator("targets", mode="before")
    @classmethod
    def legacy_fake_default(cls, value):
        if isinstance(value, list):
            return [
                {"platform": "fake", **item} if isinstance(item, dict) else item for item in value
            ]
        return value


class FileSetUnit(StrictModel):
    id: str = Field(min_length=1)
    mode: Literal["file_set"]
    files: list[FileEntry] = Field(default_factory=list)
    directories: list[DirectoryEntry] = Field(default_factory=list)
    targets: list[FileSetTarget] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_tree(self):
        if not self.files and not self.directories:
            raise ValueError("file_set 单元至少包含一个文件或一个目录")
        dir_ids = [d.id for d in self.directories]
        if len(dir_ids) != len(set(dir_ids)):
            raise ValueError("file_set 单元内目录逻辑 ID 重复")
        file_assets = [f.asset for f in self.files]
        if len(file_assets) != len(set(file_assets)):
            raise ValueError("file_set 单元内存在重复文件素材引用")

        dir_paths = {}
        for directory in self.directories:
            key = directory.relative_path.casefold()
            if key in dir_paths:
                raise ValueError(f"目录目标路径碰撞: {directory.relative_path}")
            dir_paths[key] = directory.relative_path

        file_paths = {}
        for entry in self.files:
            key = entry.relative_path.casefold()
            if key in file_paths:
                raise ValueError(f"文件目标路径碰撞: {entry.relative_path}")
            if key in dir_paths:
                raise ValueError(f"文件与目录目标路径冲突: {entry.relative_path}")
            file_paths[key] = entry.relative_path

        # 所有嵌套目录与文件的每一级父目录都必须在 directories 中显式声明，保证稳定目录 ID 与依赖链
        for directory in self.directories:
            parts = directory.relative_path.split("/")
            for depth in range(1, len(parts)):
                ancestor = "/".join(parts[:depth])
                if ancestor.casefold() not in dir_paths:
                    raise ValueError(
                        f"目录 {directory.relative_path} 缺少显式父目录声明: {ancestor}"
                    )
        for entry in self.files:
            parts = entry.relative_path.split("/")
            for depth in range(1, len(parts)):
                ancestor = "/".join(parts[:depth])
                if ancestor.casefold() not in dir_paths:
                    raise ValueError(f"文件 {entry.relative_path} 缺少显式父目录声明: {ancestor}")
                if ancestor.casefold() in file_paths:
                    raise ValueError(f"文件路径冲突：父级路径 {ancestor} 同时被声明为文件")
        return self


UploadUnit = Annotated[Unit | FileSetUnit, Field(discriminator="mode")]


class Manifest(StrictModel):
    version: Literal[1, 2]
    work: WorkMetadata
    assets: Assets
    upload_units: list[UploadUnit] = Field(min_length=1)

    @field_validator("version", mode="before")
    @classmethod
    def integer_version(cls, value):
        if type(value) is not int:
            raise ValueError("version 必须为整数")
        return value

    @model_validator(mode="after")
    def references(self):
        if self.version == 1:
            if "files" in self.assets.model_fields_set or self.assets.files:
                raise ValueError("version 1 清单不支持 assets.files，请使用 version 2")
            if any(isinstance(unit, FileSetUnit) for unit in self.upload_units):
                raise ValueError("version 1 清单不支持 file_set 单元，请使用 version 2")
        groups = [self.assets.videos, self.assets.covers, self.assets.subtitles, self.assets.files]
        ids = [a.id for group in groups for a in group]
        if len(ids) != len(set(ids)):
            raise ValueError("素材 ID 必须在作品内唯一")
        units = [u.id for u in self.upload_units]
        if len(units) != len(set(units)):
            raise ValueError("单元 ID 重复")
        videos, covers, subs, generic_files = [set(a.id for a in g) for g in groups]
        all_assets = videos | covers | subs | generic_files
        video_units = [u for u in self.upload_units if isinstance(u, Unit)]
        for metadata in [
            self.work,
            *[u.metadata_overrides for u in video_units],
            *[v.metadata for v in self.assets.videos],
        ]:
            if metadata.cover is not None and metadata.cover not in covers:
                raise ValueError("封面引用不存在或类型错误")
        for v in self.assets.videos:
            if not set(v.subtitles) <= subs or len(v.subtitles) != len(set(v.subtitles)):
                raise ValueError("字幕引用不存在或重复")
        for unit in self.upload_units:
            if isinstance(unit, Unit):
                if not set(unit.videos) <= videos or len(unit.videos) != len(set(unit.videos)):
                    raise ValueError("视频引用不存在或重复")
            else:
                if not {entry.asset for entry in unit.files} <= all_assets:
                    raise ValueError("file_set 文件引用不存在")
            targets = [(t.platform, t.account) for t in unit.targets if t.enabled]
            if len(targets) != len(set(targets)):
                raise ValueError("单元内启用目标重复")

        # 跨 file_set 单元远端路径碰撞检测：同账号不允许两个文件同远端路径，也不允许文件与目录同远端路径
        remote_files_by_target: dict[tuple[str, str], dict[str, str]] = {}
        remote_dirs_by_target: dict[tuple[str, str], set[str]] = {}
        for unit in self.upload_units:
            if not isinstance(unit, FileSetUnit):
                continue
            for target in unit.targets:
                if not target.enabled:
                    continue
                tkey = (target.platform, target.account)
                files_map = remote_files_by_target.setdefault(tkey, {})
                dirs_set = remote_dirs_by_target.setdefault(tkey, set())
                base = target.options.remote_directory
                if base != "/":
                    base_cf = base.casefold()
                    if base_cf in files_map:
                        raise ValueError(f"跨单元远端路径冲突（文件与目标目录同名）: {base}")
                    dirs_set.add(base_cf)
                for directory in unit.directories:
                    full = (
                        f"/{directory.relative_path}"
                        if base == "/"
                        else f"{base}/{directory.relative_path}"
                    )
                    full_cf = full.casefold()
                    if full_cf in files_map:
                        raise ValueError(f"跨单元远端路径冲突（文件与目录同名）: {full}")
                    dirs_set.add(full_cf)
                for entry in unit.files:
                    full = (
                        f"/{entry.relative_path}"
                        if base == "/"
                        else f"{base}/{entry.relative_path}"
                    )
                    full_cf = full.casefold()
                    if full_cf in files_map or full_cf in dirs_set:
                        raise ValueError(f"跨单元远端目标路径碰撞: {full}")
                    files_map[full_cf] = full
        return self

    def normalized(self):
        result = self.model_dump(mode="json")
        # 严格保持 version 1 的旧规范化投影（不含 assets.files），确保升级后旧请求原键重放字节级一致。
        if self.version == 1:
            result["assets"].pop("files", None)
        # Overrides must distinguish absent (inherit) from explicit null (clear).
        result["work"] = self.work.model_dump(mode="json", exclude_unset=True)
        result["work"]["ready"] = self.work.ready
        for field, default in (("description", ""), ("tags", []), ("cover", None)):
            result["work"].setdefault(field, default)
        for unit, value in zip(self.upload_units, result["upload_units"]):
            if isinstance(unit, Unit):
                value["metadata_overrides"] = unit.metadata_overrides.model_dump(exclude_unset=True)
                for target in value["targets"]:
                    if target["platform"] == "bilibili" and not target["options"]["hide_in_space"]:
                        # Omission and false keep the same legacy manifest and request replay key.
                        target["options"].pop("hide_in_space")
            else:
                for target in value["targets"]:
                    if (
                        target["platform"] == "gdrive"
                        and target["options"].get("remote_directory_id") is None
                    ):
                        target["options"].pop("remote_directory_id", None)
        for video, value in zip(self.assets.videos, result["assets"]["videos"]):
            value["metadata"] = video.metadata.model_dump(exclude_unset=True)
        return result


class RetryPolicy(StrictModel):
    max_attempts: int = Field(default=3, ge=1, le=100)
    retry_delays_seconds: list[int] = Field(default_factory=lambda: [30, 120])

    @model_validator(mode="after")
    def delays(self):
        if len(self.retry_delays_seconds) != self.max_attempts - 1 or any(
            x < 0 for x in self.retry_delays_seconds
        ):
            raise ValueError("重试间隔必须非负且长度为 max_attempts - 1")
        return self


class Registration(StrictModel):
    directory: str
    manifest: Manifest


class Submission(StrictModel):
    """管理提交可使用内联 manifest，或同时提供 manifest_path、asset_root 和 expected_version 核验已登记的文件。"""

    execution_type: Literal["immediate", "scheduled"] = "immediate"
    scheduled_at: str | None = None
    max_lateness_seconds: int = Field(default=86400, ge=0)
    retry_policy: RetryPolicy = Field(default_factory=RetryPolicy)
    directory: str | None = None
    manifest: Manifest | None = None
    manifest_path: LocalPath | None = None
    asset_root: LocalPath | None = None
    expected_version: Version | None = None

    @field_validator("manifest_path", "asset_root")
    @classmethod
    def normalize_path(cls, value):
        return lexical_root(value) if value is not None else None

    @model_validator(mode="after")
    def execution(self):
        if self.execution_type == "scheduled":
            if self.scheduled_at is None:
                raise ValueError("定时任务需要 scheduled_at")
            self.scheduled_at = utc(timestamp(self.scheduled_at))
        elif (
            "scheduled_at" in self.model_fields_set
            or "max_lateness_seconds" in self.model_fields_set
        ):
            raise ValueError("立即任务不能提供定时时间或迟到配置")
        if self.directory is not None and self.manifest is None:
            raise ValueError("提供 directory 时必须同时提供 manifest")
        binding = (self.manifest_path, self.asset_root, self.expected_version)
        if any(value is not None for value in binding):
            if None in binding or self.manifest is not None:
                raise ValueError("清单路径、素材根及预期版本须一并提供，并与内联清单分开使用")
        return self


class ResolutionRequest(StrictModel):
    conclusion: Literal["succeeded", "failed", "uncertain"]
    reason: str = Field(min_length=1)
    evidence_refs: list[str] = Field(default_factory=list)
    expected_task_version: int = Field(ge=1)

    @field_validator("reason")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("需要非空理由")
        return value


class DirectoryResolutionRequest(StrictModel):
    conclusion: Literal["succeeded", "failed", "uncertain"]
    reason: str = Field(min_length=1)
    evidence_refs: list[str] = Field(default_factory=list)
    expected_version: int = Field(ge=1)
    remote_fs_id: str | None = None

    @field_validator("reason")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("需要非空理由")
        return value

    @field_validator("remote_fs_id")
    @classmethod
    def valid_optional_remote_fs_id(cls, value):
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned or not (
            GDRIVE_FOLDER_ID_PATTERN.fullmatch(cleaned) or re.fullmatch(r"[1-9][0-9]*", cleaned)
        ):
            raise ValueError("remote_fs_id 格式非法")
        return cleaned


class ScheduleRequest(StrictModel):
    enabled: bool = True
    parent_directory: str
    kind: Literal["daily", "weekly"]
    local_time: str
    timezone: str = "Asia/Shanghai"
    weekday: int | None = Field(default=None, ge=1, le=7)
    max_lateness_seconds: int = Field(default=86400, ge=0)
    retry_policy: RetryPolicy = Field(default_factory=RetryPolicy)

    @model_validator(mode="after")
    def time_rule(self):
        from datetime import time
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        if not re.fullmatch(r"\d{2}:\d{2}:\d{2}", self.local_time):
            raise ValueError("local_time 使用 HH:mm:ss")
        time.fromisoformat(self.local_time)
        try:
            ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("未知 IANA 时区") from exc
        if (self.kind == "weekly") != (self.weekday is not None):
            raise ValueError("仅每周规则必须提供 weekday")
        return self


class SchedulePatch(StrictModel):
    expected_version: int = Field(ge=1)
    enabled: bool | None = None
    parent_directory: str | None = None
    kind: Literal["daily", "weekly"] | None = None
    local_time: str | None = None
    timezone: str | None = None
    weekday: int | None = Field(default=None, ge=1, le=7)
    max_lateness_seconds: int | None = Field(default=None, ge=0)
    retry_policy: RetryPolicy | None = None


class Empty(StrictModel):
    pass


class CollectionCandidate(StrictModel):
    aid: int = Field(ge=1)


class CollectionRetry(StrictModel):
    confirmed_absent_at_sequence: int | None = Field(default=None, ge=1)


class CollectionSummary(StrictModel):
    name: str
    state: Literal["awaiting_upload", "needs_id", "pending", "uncertain", "failed", "joined"]
    aid: int | None = None
    bvid: str | None = None
    season_id: int | None = None
    match_count: int | None = None
    notice: str | None = None
    error: str | None = None
