from pathlib import Path, PurePosixPath

from pydantic import ValidationError

from upload_platform.application.contracts import (
    Manifest,
    RESERVED_DIRECTORY_LOGICAL_ID,
    normalize_baidu_remote_path,
)
from upload_platform.domain.core import Problem
from upload_platform.infrastructure.files import (
    asset_info,
    asset_info_at,
    directory_info_at,
    reject_reparse_root,
    relative_path,
    root_path,
)


def _join_remote_path(remote_directory: str, relative: str) -> str:
    base = normalize_baidu_remote_path(remote_directory)
    if base == "/":
        return normalize_baidu_remote_path("/" + relative)
    return normalize_baidu_remote_path(f"{base}/{relative}")


def _parent_relative(rel: str) -> str | None:
    if "/" not in rel:
        return None
    return rel.rsplit("/", 1)[0]


def _selected_unit(manifest, selection):
    """Keep the complete public description, but touch only the requested dependency chain."""
    unit = next(
        (
            u
            for u in manifest["upload_units"]
            if u["id"] == selection["unit_logical_id"] and u["mode"] == "file_set"
        ),
        None,
    )
    if unit is None:
        raise Problem("submission_removed", "原文件集已移除或改变")
    targets = [
        dict(t)
        for t in unit["targets"]
        if t["enabled"]
        and t["platform"] == selection["platform"]
        and t["account"] in (selection["account_id"], selection["reference"])
    ]
    if len(targets) != 1:
        raise Problem("submission_removed", "原目标已移除或重复")
    files = [f for f in unit["files"] if f["asset"] == selection.get("item_key")]
    directory_id = selection.get("directory_logical_id")
    if directory_id == RESERVED_DIRECTORY_LOGICAL_ID:
        parent = None
    elif directory_id:
        parent = next(
            (d["relative_path"] for d in unit["directories"] if d["id"] == directory_id), None
        )
        if not parent:
            raise Problem("submission_removed", "原目录已移除")
    elif files:
        parent = _parent_relative(files[0]["relative_path"])
    else:
        raise Problem("submission_removed", "原文件已移除")
    ancestors = set()
    while parent:
        ancestors.add(parent.casefold())
        parent = _parent_relative(parent)
    dirs = [d for d in unit["directories"] if d["relative_path"].casefold() in ancestors]
    return {**unit, "files": files, "directories": dirs, "targets": targets}


def validate_manifest(
    directory,
    value,
    *,
    fixed_root=False,
    selection=None,
    raw_asset_root=None,
    progress=None,
    verify_assets: bool = True,
    verified_assets: dict[str, dict] | None = None,
):
    try:
        model = value if isinstance(value, Manifest) else Manifest.model_validate(value)
    except ValidationError as exc:
        raise Problem(
            "invalid_manifest",
            "描述文件不符合契约",
            details={"errors": exc.errors(include_input=False, include_context=False)},
        ) from exc
    has_file_set = any(unit.mode == "file_set" for unit in model.upload_units)
    # 统一入口已解析本机路径。文件集须从调用方给出的路径查联接，再与解析结果比对。
    source = directory
    if has_file_set:
        source = raw_asset_root or directory
        reject_reparse_root(source)
    root = root_path(source)
    if fixed_root and str(root) != directory:
        raise Problem("invalid_path", "已校验的素材根目录位置已改变")
    manifest = model.normalized()
    full = manifest
    if selection:
        manifest = {**manifest, "upload_units": [_selected_unit(manifest, selection)]}

    # 识别哪些素材被 file_set 引用，对 file_set 引用强制拒绝符号链接、目录联接与重解析点
    file_set_asset_ids = {
        entry["asset"]
        for unit in manifest["upload_units"]
        if unit["mode"] == "file_set"
        for entry in unit["files"]
    }
    assets = {}
    verified_dirs: set[Path] = set()
    emit_file_progress = bool(progress and verify_assets and verified_assets is None)
    total = 0
    if emit_file_progress:
        total = (
            sum(map(len, manifest["assets"].values())) if not selection else len(file_set_asset_ids)
        )
        if total:
            progress("files", done=0, total=total)
    for role, group in manifest["assets"].items():
        for item in group:
            if selection and item["id"] not in file_set_asset_ids:
                continue
            if verified_assets is not None and item["path"] in verified_assets:
                info = verified_assets[item["path"]]
            elif not verify_assets:
                info = {"relative_path": relative_path(item["path"]), "size": 0, "mtime_ns": 0}
            elif role == "files" or item["id"] in file_set_asset_ids:
                info = asset_info_at(root, item["path"], verified_dirs=verified_dirs)
            else:
                info = asset_info(root, item["path"], fixed_root=fixed_root)
            assets[item["id"]] = {**item, "role": role, **info}
            if emit_file_progress:
                progress("files", done=len(assets), total=total)

    expanded = []
    expanded_directories = []
    fields = ("title", "description", "tags", "cover")
    checked_dirs = 0
    for unit in manifest["upload_units"]:
        if unit["mode"] == "file_set":
            checked_dirs = _expand_file_set_unit(
                root,
                assets,
                unit,
                expanded,
                expanded_directories,
                checked_dirs,
                progress,
                verified_dirs,
                verify_directories=verify_assets and verified_assets is None,
            )
            continue
        sets = [[v] for v in unit["videos"]] if unit["mode"] == "independent" else [unit["videos"]]
        for video_ids in sets:
            metadata = {"title": None, "description": "", "tags": [], "cover": None}
            sources = {key: "default" for key in fields}
            layers = [("work", manifest["work"]), ("unit", unit["metadata_overrides"])]
            if unit["mode"] == "independent":
                layers.append(("video", assets[video_ids[0]]["metadata"]))
            for label, layer in layers:
                for key in fields:
                    if key in layer:
                        metadata[key] = layer[key]
                        sources[key] = label
            if not metadata["title"] or not metadata["title"].strip():
                raise Problem(
                    "invalid_metadata", "最终投稿标题必须非空", details={"unit": unit["id"]}
                )
            parts, references = [], []
            for video_id in video_ids:
                video = assets[video_id]
                title = video["metadata"].get(
                    "title", PurePosixPath(video["path"].replace("\\", "/")).stem
                )
                if not title.strip():
                    raise Problem("invalid_metadata", "分 P 标题不能为空")
                parts.append(
                    {
                        "video_id": video_id,
                        "title": title,
                        "title_source": "video" if "title" in video["metadata"] else "filename",
                        "subtitles": [
                            {"id": s, "language": assets[s]["language"]} for s in video["subtitles"]
                        ],
                    }
                )
                references.append({"asset_id": video_id, "role": "video", "video_id": video_id})
                references.extend(
                    {"asset_id": s, "role": "subtitle", "video_id": video_id}
                    for s in video["subtitles"]
                )
            if metadata["cover"]:
                references.append(
                    {"asset_id": metadata["cover"], "role": "cover", "video_id": None}
                )
            for target in unit["targets"]:
                if target["enabled"]:
                    expanded.append(
                        {
                            "unit_id": unit["id"],
                            "mode": unit["mode"],
                            "item_key": "group" if unit["mode"] == "multipart" else video_ids[0],
                            "target": target,
                            **(
                                {"collection_name": manifest["work"]["collection_name"]}
                                if target["platform"] == "bilibili"
                                and "collection_name" in manifest["work"]
                                else {}
                            ),
                            "metadata": metadata,
                            "sources": sources,
                            "parts": parts,
                            "assets": references,
                            "scope": "group (video description/tags/cover do not override group)"
                            if unit["mode"] == "multipart"
                            else "video",
                        }
                    )
    return {
        "directory": str(root),
        "manifest": manifest,
        **({"full_manifest": full} if selection else {}),
        "assets": assets,
        "expanded": expanded,
        "expanded_directories": expanded_directories,
    }


def _expand_file_set_unit(
    root: Path,
    assets,
    unit,
    expanded,
    expanded_directories,
    checked_dirs,
    progress,
    verified_dirs: set[Path] | None = None,
    *,
    verify_directories: bool = True,
):
    # 拒绝同一 file_set 单元内重复引用同一本机源文件（例如既选父目录又选子文件）
    seen_sources = set()
    for entry in unit["files"]:
        asset = assets[entry["asset"]]
        source_key = asset["relative_path"].casefold()
        if source_key in seen_sources:
            raise Problem(
                "duplicate_source_file",
                "同一文件集不能重复引用相同的本地源文件",
                details={"unit": unit["id"], "relative_path": asset["relative_path"]},
            )
        seen_sources.add(source_key)

    # 校验每个声明的本地目录真实存在、可读、不是普通文件，且路径链不含重解析点
    if progress and verify_directories and unit["directories"] and not checked_dirs:
        progress("directories", done=0)
    for directory in unit["directories"]:
        if verify_directories:
            directory_info_at(root, directory["relative_path"], verified_dirs=verified_dirs)
            if progress:
                checked_dirs += 1
                progress("directories", done=checked_dirs)
        else:
            relative_path(directory["relative_path"])

    dir_by_path = {
        directory["relative_path"].casefold(): directory["id"] for directory in unit["directories"]
    }
    ordered_dirs = sorted(
        unit["directories"],
        key=lambda d: (d["relative_path"].count("/"), d["relative_path"].casefold(), d["id"]),
    )

    for target in unit["targets"]:
        if not target["enabled"]:
            continue
        remote_dir = normalize_baidu_remote_path(target["options"]["remote_directory"])
        has_target_root = remote_dir != "/"
        if has_target_root:
            expanded_directories.append(
                {
                    "unit_id": unit["id"],
                    "mode": "file_set",
                    "directory_logical_id": RESERVED_DIRECTORY_LOGICAL_ID,
                    "parent_directory_logical_id": None,
                    "relative_path": "",
                    "remote_path": remote_dir,
                    "target": target,
                }
            )
        for directory in ordered_dirs:
            parent_rel = _parent_relative(directory["relative_path"])
            if parent_rel is not None:
                parent_id = dir_by_path[parent_rel.casefold()]
            else:
                parent_id = RESERVED_DIRECTORY_LOGICAL_ID if has_target_root else None
            expanded_directories.append(
                {
                    "unit_id": unit["id"],
                    "mode": "file_set",
                    "directory_logical_id": directory["id"],
                    "parent_directory_logical_id": parent_id,
                    "relative_path": directory["relative_path"],
                    "remote_path": _join_remote_path(remote_dir, directory["relative_path"]),
                    "target": target,
                }
            )
        for entry in unit["files"]:
            asset = assets[entry["asset"]]
            parent_rel = _parent_relative(entry["relative_path"])
            if parent_rel is not None:
                parent_id = dir_by_path[parent_rel.casefold()]
            else:
                parent_id = RESERVED_DIRECTORY_LOGICAL_ID if has_target_root else None
            expanded.append(
                {
                    "unit_id": unit["id"],
                    "mode": "file_set",
                    "item_key": entry["asset"],
                    "target": target,
                    "relative_path": entry["relative_path"],
                    "remote_path": _join_remote_path(remote_dir, entry["relative_path"]),
                    "parent_directory_logical_id": parent_id,
                    "size": asset["size"],
                    "metadata": {
                        "title": PurePosixPath(entry["relative_path"]).name,
                        "description": "",
                        "tags": [],
                        "cover": None,
                    },
                    "sources": {
                        "title": "filename",
                        "description": "default",
                        "tags": "default",
                        "cover": "default",
                    },
                    "parts": [],
                    "assets": [
                        {
                            "asset_id": entry["asset"],
                            "role": "file",
                            "video_id": None,
                        }
                    ],
                    "scope": "file",
                }
            )
    return checked_dirs
