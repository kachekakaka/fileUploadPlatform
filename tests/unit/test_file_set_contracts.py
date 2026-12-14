from copy import deepcopy
import os
from pathlib import Path
import subprocess
import sys

import pytest
from pydantic import ValidationError

from upload_platform.application.contracts import (
    BaiduOptions,
    Manifest,
    normalize_baidu_remote_path,
)
from upload_platform.application.manifest import validate_manifest
from upload_platform.domain.core import (
    DIRECTORY_TRANSITIONS,
    Problem,
    aggregate,
    canonical,
    transition,
    uid,
)


def _v2_file_set_manifest(work_id=None, *, files=None, directories=None, remote_directory="/备份"):
    return {
        "version": 2,
        "work": {
            "id": work_id or uid(),
            "ready": True,
            "title": "项目A备份",
        },
        "assets": {
            "files": [
                {"id": "file_notes", "path": "项目A/说明.txt"},
                {"id": "file_video", "path": "项目A/视频/片段.mp4"},
                {"id": "file_empty", "path": "项目A/空文件.txt"},
            ]
            if files is None
            else files,
        },
        "upload_units": [
            {
                "id": "baidu_backup",
                "mode": "file_set",
                "files": [
                    {"asset": "file_notes", "relative_path": "项目A/说明.txt"},
                    {"asset": "file_video", "relative_path": "项目A/视频/片段.mp4"},
                    {"asset": "file_empty", "relative_path": "项目A/空文件.txt"},
                ]
                if files is None
                else [{"asset": f["id"], "relative_path": f["path"]} for f in files],
                "directories": [
                    {"id": "dir_root", "relative_path": "项目A"},
                    {"id": "dir_videos", "relative_path": "项目A/视频"},
                    {"id": "dir_empty", "relative_path": "项目A/空目录"},
                ]
                if directories is None
                else directories,
                "targets": [
                    {
                        "platform": "baidu",
                        "account": "baidu-acct-1",
                        "enabled": True,
                        "options": {
                            "remote_directory": remote_directory,
                            "conflict_policy": "fail",
                        },
                    }
                ],
            }
        ],
    }


def test_v1_manifest_normalization_remains_byte_identical_for_legacy_replay(work_factory):
    _, raw = work_factory()
    # Add a Bilibili target with hide_in_space=False to ensure legacy omission is preserved.
    raw["upload_units"][0]["targets"].append(
        {
            "platform": "bilibili",
            "account": "bili-1",
            "enabled": True,
            "options": {
                "category_id": 17,
                "copyright": 1,
                "publish_mode": "self_only",
                "hide_in_space": False,
            },
        }
    )
    normalized = Manifest.model_validate(raw).normalized()
    assert normalized["version"] == 1
    assert set(normalized["assets"]) == {"videos", "covers", "subtitles"}
    assert "files" not in normalized["assets"]
    assert set(normalized["upload_units"][0]) == {
        "id",
        "mode",
        "metadata_overrides",
        "videos",
        "targets",
    }
    bili_target = normalized["upload_units"][0]["targets"][1]
    assert "hide_in_space" not in bili_target["options"]

    # v1 must strictly reject v2-only fields/modes/platforms.
    for bad in [
        {**deepcopy(raw), "assets": {**deepcopy(raw["assets"]), "files": []}},
        {
            **deepcopy(raw),
            "upload_units": [
                {
                    "id": "fs",
                    "mode": "file_set",
                    "directories": [{"id": "d1", "relative_path": "空目录"}],
                    "targets": [
                        {
                            "platform": "baidu",
                            "account": "baidu-1",
                            "options": {"remote_directory": "/备份"},
                        }
                    ],
                }
            ],
        },
    ]:
        with pytest.raises(ValidationError):
            Manifest.model_validate(bad)


def test_v2_file_set_manifest_expands_files_zero_byte_empty_dirs_without_reading_bytes(
    tmp_path, monkeypatch
):
    root = tmp_path / "source"
    (root / "项目A" / "视频").mkdir(parents=True)
    (root / "项目A" / "空目录").mkdir(parents=True)
    (root / "项目A" / "说明.txt").write_bytes(b"hello baidu")
    (root / "项目A" / "视频" / "片段.mp4").write_bytes(b"fake-video-bytes")
    (root / "项目A" / "空文件.txt").write_bytes(b"")

    manifest = _v2_file_set_manifest()

    import builtins

    actual_open = builtins.open
    resolve = Path.resolve
    fstat = os.fstat
    roots = []
    resolved_files = []
    inspected = []

    def counted_resolve(path, *args, **kwargs):
        if path == root:
            roots.append(path)
        elif path.suffix in (".txt", ".mp4"):
            resolved_files.append(path)
        return resolve(path, *args, **kwargs)

    def counted_fstat(fd):
        info = fstat(fd)
        inspected.append(info.st_size)
        return info

    class NoRead:
        def __init__(self, stream):
            self.stream = stream

        def fileno(self):
            return self.stream.fileno()

        def close(self):
            return self.stream.close()

        def read(self, *_):
            raise AssertionError("登记与预览不得读取文件内容")

    def guarded(path, mode="r", **kwargs):
        stream = actual_open(path, mode, **kwargs)
        if "b" in mode:
            return NoRead(stream)
        return stream

    monkeypatch.setattr(builtins, "open", guarded)
    monkeypatch.setattr(Path, "resolve", counted_resolve)
    monkeypatch.setattr(os, "fstat", counted_fstat)

    prepared = validate_manifest(str(root), manifest)
    assert roots == [root]  # 3 个文件和 3 个目录共用一次根解析
    if sys.platform == "win32":
        assert not resolved_files  # 直接从可读句柄核对最终路径
    assert inspected == [len(b"hello baidu"), len(b"fake-video-bytes"), 0]
    assert prepared["directory"] == str(root)
    assert prepared["manifest"]["version"] == 2
    assert prepared["assets"]["file_empty"]["size"] == 0
    assert prepared["assets"]["file_notes"]["size"] == len(b"hello baidu")

    # 3 file items expanded cleanly with frozen remote paths and parent dir dependencies.
    assert len(prepared["expanded"]) == 3
    by_key = {item["item_key"]: item for item in prepared["expanded"]}
    assert by_key["file_notes"]["mode"] == "file_set"
    assert by_key["file_notes"]["remote_path"] == "/备份/项目A/说明.txt"
    assert by_key["file_notes"]["parent_directory_logical_id"] == "dir_root"
    assert by_key["file_video"]["remote_path"] == "/备份/项目A/视频/片段.mp4"
    assert by_key["file_video"]["parent_directory_logical_id"] == "dir_videos"
    assert by_key["file_empty"]["remote_path"] == "/备份/项目A/空文件.txt"
    assert by_key["file_empty"]["parent_directory_logical_id"] == "dir_root"

    # 4 directories topologically ordered: target root -> 项目A -> 项目A/视频 & 项目A/空目录.
    dirs = prepared["expanded_directories"]
    assert [
        (d["directory_logical_id"], d["remote_path"], d["parent_directory_logical_id"])
        for d in dirs
    ] == [
        ("__target_root__", "/备份", None),
        ("dir_root", "/备份/项目A", "__target_root__"),
        ("dir_empty", "/备份/项目A/空目录", "dir_root"),
        ("dir_videos", "/备份/项目A/视频", "dir_root"),
    ]


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows handle path verification")
def test_file_set_checks_leaf_and_actual_opened_file(tmp_path, monkeypatch):
    from upload_platform.infrastructure import files

    root = tmp_path / "media"
    root.mkdir()
    (root / "folder").mkdir()
    (root / "clip.mp4").write_bytes(b"inside")
    outside = tmp_path / "clip.mp4"
    outside.write_bytes(b"outside")
    opened = []

    def redirected(path, mode):
        # 模拟路径检查后打开了根外文件，实际句柄仍须拒绝并关闭。
        handle = outside.open(mode)
        opened.append(handle)
        return handle

    monkeypatch.setattr(files, "open", redirected, raising=False)
    with pytest.raises(Problem) as directory:
        files.asset_info_at(root, "folder")
    assert directory.value.code == "invalid_path" and not opened
    with pytest.raises(Problem) as escaped:
        files.asset_info_at(root, "clip.mp4")
    assert escaped.value.code == "invalid_path"
    assert len(opened) == 1 and opened[0].closed


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows directory junctions")
def test_file_set_rechecks_shared_parent_when_referencing_video(tmp_path, monkeypatch):
    from upload_platform.application import manifest as validation

    root = tmp_path / "media"
    folder = root / "shared"
    folder.mkdir(parents=True)
    videos = [{"id": name, "path": f"shared/{name}.mp4"} for name in ("a", "b")]
    for item in videos:
        (root / item["path"]).write_bytes(b"sample")
    manifest = _v2_file_set_manifest(
        files=videos, directories=[{"id": "d", "relative_path": "shared"}]
    )
    manifest["assets"] = {"videos": videos}
    inspect = validation.asset_info_at
    inspected = []

    def swap_after_first(base, relative, **kwargs):
        info = inspect(base, relative, **kwargs)
        inspected.append(relative)
        if len(inspected) == 1:
            # 目标仍在根内，仅检查最终位置无法发现这次联接替换。
            moved = root / "moved"
            folder.rename(moved)
            subprocess.run(
                [
                    "pwsh",
                    "-NoProfile",
                    "-Command",
                    "New-Item -ItemType Junction -Path $env:LINK_PATH -Target $env:LINK_TARGET",
                ],
                env={**os.environ, "LINK_PATH": str(folder), "LINK_TARGET": str(moved)},
                check=True,
                capture_output=True,
            )
        return info

    monkeypatch.setattr(validation, "asset_info_at", swap_after_first)
    with pytest.raises(Problem) as error:
        validate_manifest(str(root), manifest, fixed_root=True)
    assert error.value.code == "unsupported_reparse_point"
    assert error.value.details["relative_path"] == "shared/b.mp4"
    assert inspected == ["shared/a.mp4"]


def test_v2_directory_only_file_set_and_mixed_bilibili_baidu_work(tmp_path):
    root = tmp_path / "mixed"
    (root / "空根" / "子空目录").mkdir(parents=True)
    (root / "clip.mp4").write_bytes(b"video-data")

    # 1. Directory-only batch
    dir_only = _v2_file_set_manifest(
        files=[],
        directories=[
            {"id": "d_root", "relative_path": "空根"},
            {"id": "d_sub", "relative_path": "空根/子空目录"},
        ],
        remote_directory="/",
    )
    prepared_dir_only = validate_manifest(str(root), dir_only)
    assert prepared_dir_only["expanded"] == []
    assert [
        (d["directory_logical_id"], d["remote_path"], d["parent_directory_logical_id"])
        for d in prepared_dir_only["expanded_directories"]
    ] == [
        ("d_root", "/空根", None),
        ("d_sub", "/空根/子空目录", "d_root"),
    ]

    # 2. Mixed work: Bilibili multipart + Baidu file_set sharing same local source without copying
    mixed = {
        "version": 2,
        "work": {"id": uid(), "ready": True, "title": "双平台作品"},
        "assets": {
            "videos": [{"id": "v1", "path": "clip.mp4"}],
            "files": [{"id": "f1", "path": "clip.mp4"}],
        },
        "upload_units": [
            {
                "id": "bili_unit",
                "mode": "multipart",
                "videos": ["v1"],
                "targets": [
                    {
                        "platform": "bilibili",
                        "account": "bili-1",
                        "options": {
                            "category_id": 17,
                            "copyright": 1,
                            "publish_mode": "self_only",
                        },
                    }
                ],
            },
            {
                "id": "baidu_unit",
                "mode": "file_set",
                "files": [{"asset": "f1", "relative_path": "clip.mp4"}],
                "directories": [],
                "targets": [
                    {
                        "platform": "baidu",
                        "account": "baidu-1",
                        "options": {"remote_directory": "/录播备份", "conflict_policy": "fail"},
                    }
                ],
            },
        ],
    }
    prepared_mixed = validate_manifest(str(root), mixed)
    assert [item["target"]["platform"] for item in prepared_mixed["expanded"]] == [
        "bilibili",
        "baidu",
    ]
    assert len(prepared_mixed["expanded_directories"]) == 1
    assert prepared_mixed["expanded_directories"][0]["remote_path"] == "/录播备份"

    # Cross-platform misuse rejected strictly
    bad_bili_on_fileset = deepcopy(mixed)
    bad_bili_on_fileset["upload_units"][1]["targets"] = bad_bili_on_fileset["upload_units"][0][
        "targets"
    ]
    with pytest.raises(ValidationError):
        Manifest.model_validate(bad_bili_on_fileset)

    bad_baidu_on_video = deepcopy(mixed)
    bad_baidu_on_video["upload_units"][0]["targets"] = bad_baidu_on_video["upload_units"][1][
        "targets"
    ]
    with pytest.raises(ValidationError):
        Manifest.model_validate(bad_baidu_on_video)


@pytest.mark.parametrize(
    "bad_remote",
    [
        "备份",
        " /备份",
        "/备份 ",
        "/a//b",
        "/a/../b",
        "/a:b",
        "/a*b",
        "/a?b",
        "/a|b",
        "/a\\b",
        "/" + "x" * 256,
        "/a/\x01b",
    ],
)
def test_baidu_remote_path_and_conflict_policy_rejections(bad_remote):
    with pytest.raises((ValueError, Problem)):
        normalize_baidu_remote_path(bad_remote)
    with pytest.raises(ValidationError):
        BaiduOptions(remote_directory=bad_remote, conflict_policy="fail")


def test_baidu_options_forbids_overwrite_or_rename():
    for policy in ("overwrite", "rename", "skip"):
        with pytest.raises(ValidationError):
            BaiduOptions(remote_directory="/备份", conflict_policy=policy)
    normalized = BaiduOptions(remote_directory="/备份/子目录/").remote_directory
    assert normalized == "/备份/子目录"


def test_file_set_rejects_collisions_missing_parent_dirs_and_junctions(tmp_path):
    root = tmp_path / "collide"
    (root / "a").mkdir(parents=True)
    (root / "a" / "one.txt").write_bytes(b"1")
    (root / "a" / "two.txt").write_bytes(b"2")

    # 1. Case-insensitive remote path collision
    case_collision = {
        "version": 2,
        "work": {"id": uid(), "ready": True, "title": "碰撞"},
        "assets": {
            "files": [
                {"id": "f1", "path": "a/one.txt"},
                {"id": "f2", "path": "a/two.txt"},
            ]
        },
        "upload_units": [
            {
                "id": "u1",
                "mode": "file_set",
                "files": [
                    {"asset": "f1", "relative_path": "a/Same.txt"},
                    {"asset": "f2", "relative_path": "a/same.txt"},
                ],
                "directories": [{"id": "da", "relative_path": "a"}],
                "targets": [
                    {
                        "platform": "baidu",
                        "account": "baidu-1",
                        "options": {"remote_directory": "/备份"},
                    }
                ],
            }
        ],
    }
    with pytest.raises(ValidationError):
        Manifest.model_validate(case_collision)

    # 2. File and directory share same remote path
    file_dir_collision = deepcopy(case_collision)
    file_dir_collision["upload_units"][0]["files"] = [
        {"asset": "f1", "relative_path": "a"},
    ]
    with pytest.raises(ValidationError):
        Manifest.model_validate(file_dir_collision)

    # 3. Missing explicit parent directory declaration
    missing_parent = deepcopy(case_collision)
    missing_parent["upload_units"][0]["files"] = [
        {"asset": "f1", "relative_path": "a/one.txt"},
    ]
    missing_parent["upload_units"][0]["directories"] = []
    with pytest.raises(ValidationError):
        Manifest.model_validate(missing_parent)

    # 4. Duplicate local source file referenced via two asset IDs in the same file_set unit
    dup_source = {
        "version": 2,
        "work": {"id": uid(), "ready": True, "title": "重复源"},
        "assets": {
            "files": [
                {"id": "f1", "path": "a/one.txt"},
                {"id": "f2", "path": "a/one.txt"},
            ]
        },
        "upload_units": [
            {
                "id": "u1",
                "mode": "file_set",
                "files": [
                    {"asset": "f1", "relative_path": "a/one.txt"},
                    {"asset": "f2", "relative_path": "a/copy_name.txt"},
                ],
                "directories": [{"id": "da", "relative_path": "a"}],
                "targets": [
                    {
                        "platform": "baidu",
                        "account": "baidu-1",
                        "options": {"remote_directory": "/备份"},
                    }
                ],
            }
        ],
    }
    with pytest.raises(Problem) as exc:
        validate_manifest(str(root), dup_source)
    assert exc.value.code == "duplicate_source_file"

    # 5. Reparse point / Windows Junction inside asset_root is strictly rejected
    if sys.platform == "win32":
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_bytes(b"secret")
        junction = root / "linked_dir"
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
            check=True,
            capture_output=True,
        )
        # Also test an IN-ROOT junction pointing to root/a (still forbidden!)
        inner_junction = root / "inner_link"
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(inner_junction), str(root / "a")],
            check=True,
            capture_output=True,
        )
        for target_rel in ("linked_dir/secret.txt", "inner_link/one.txt"):
            parent_dir = target_rel.split("/")[0]
            j_manifest = {
                "version": 2,
                "work": {"id": uid(), "ready": True, "title": "联接拒绝"},
                "assets": {"files": [{"id": "f1", "path": target_rel}]},
                "upload_units": [
                    {
                        "id": "u1",
                        "mode": "file_set",
                        "files": [{"asset": "f1", "relative_path": target_rel}],
                        "directories": [{"id": "d1", "relative_path": parent_dir}],
                        "targets": [
                            {
                                "platform": "baidu",
                                "account": "baidu-1",
                                "options": {"remote_directory": "/备份"},
                            }
                        ],
                    }
                ],
            }
            with pytest.raises(Problem) as j_exc:
                validate_manifest(str(root), j_manifest)
            assert j_exc.value.code in ("unsupported_reparse_point", "invalid_path")

        # 6. Asset root ITSELF being a Windows junction must be rejected before resolve()
        root_junction = tmp_path / "root_as_junction"
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(root_junction), str(root)],
            check=True,
            capture_output=True,
        )
        root_j_manifest = {
            "version": 2,
            "work": {"id": uid(), "ready": True, "title": "根目录联接拒绝"},
            "assets": {"files": [{"id": "f1", "path": "a/one.txt"}]},
            "upload_units": [
                {
                    "id": "u1",
                    "mode": "file_set",
                    "files": [{"asset": "f1", "relative_path": "a/one.txt"}],
                    "directories": [{"id": "da", "relative_path": "a"}],
                    "targets": [
                        {
                            "platform": "baidu",
                            "account": "baidu-1",
                            "options": {"remote_directory": "/备份"},
                        }
                    ],
                }
            ],
        }
        with pytest.raises(Problem) as rj_exc:
            validate_manifest(str(root_junction), root_j_manifest)
        assert rj_exc.value.code == "unsupported_reparse_point"

    # 7. Missing local directory or file-as-directory declared in unit.directories is rejected
    for bad_dir_rel in ("nonexistent_dir", "a/one.txt"):
        bad_dir_manifest = {
            "version": 2,
            "work": {"id": uid(), "ready": True, "title": "无效本地目录"},
            "assets": {"files": []},
            "upload_units": [
                {
                    "id": "u1",
                    "mode": "file_set",
                    "files": [],
                    "directories": (
                        [
                            {"id": "da", "relative_path": "a"},
                            {"id": "dbad", "relative_path": bad_dir_rel},
                        ]
                        if "/" in bad_dir_rel
                        else [{"id": "dbad", "relative_path": bad_dir_rel}]
                    ),
                    "targets": [
                        {
                            "platform": "baidu",
                            "account": "baidu-1",
                            "options": {"remote_directory": "/备份"},
                        }
                    ],
                }
            ],
        }
        with pytest.raises(Problem) as dir_exc:
            validate_manifest(str(root), bad_dir_manifest)
        assert dir_exc.value.code == "invalid_path"

    # 8. Cross-file_set-unit same-account remote path collision is rejected
    cross_unit = {
        "version": 2,
        "work": {"id": uid(), "ready": True, "title": "跨单元碰撞"},
        "assets": {
            "files": [
                {"id": "f1", "path": "a/one.txt"},
                {"id": "f2", "path": "a/two.txt"},
            ]
        },
        "upload_units": [
            {
                "id": "u1",
                "mode": "file_set",
                "files": [{"asset": "f1", "relative_path": "same.txt"}],
                "directories": [],
                "targets": [
                    {
                        "platform": "baidu",
                        "account": "baidu-1",
                        "options": {"remote_directory": "/备份"},
                    }
                ],
            },
            {
                "id": "u2",
                "mode": "file_set",
                "files": [{"asset": "f2", "relative_path": "SAME.txt"}],
                "directories": [],
                "targets": [
                    {
                        "platform": "baidu",
                        "account": "baidu-1",
                        "options": {"remote_directory": "/备份"},
                    }
                ],
            },
        ],
    }
    with pytest.raises(ValidationError):
        Manifest.model_validate(cross_unit)


def test_directory_operation_and_dependency_state_transitions():
    assert "WAITING_DEPENDENCY" in DIRECTORY_TRANSITIONS
    assert "BLOCKED" in DIRECTORY_TRANSITIONS
    for old, new in [
        ("WAITING_DEPENDENCY", "QUEUED"),
        ("WAITING_DEPENDENCY", "BLOCKED"),
        ("WAITING_DEPENDENCY", "CANCELLED"),
        ("WAITING_DEPENDENCY", "EXPIRED"),
        ("QUEUED", "CLAIMED"),
        ("RUNNING", "SUCCEEDED"),
        ("RUNNING", "UNCERTAIN"),
        ("UNCERTAIN", "SUCCEEDED"),
        ("UNCERTAIN", "FAILED"),
    ]:
        transition(old, new, directory=True)

    for old, new in [
        ("WAITING_DEPENDENCY", "RUNNING"),
        ("WAITING_DEPENDENCY", "SUCCEEDED"),
        ("BLOCKED", "QUEUED"),
        ("SUCCEEDED", "BLOCKED"),
    ]:
        with pytest.raises(Problem):
            transition(old, new, directory=True)

    # Task dependency transitions
    transition("WAITING_DEPENDENCY", "QUEUED")
    transition("WAITING_DEPENDENCY", "BLOCKED")
    transition("WAITING_DEPENDENCY", "CANCELLED")
    with pytest.raises(Problem):
        transition("WAITING_DEPENDENCY", "RUNNING")

    # Aggregation semantics
    assert aggregate(["WAITING_DEPENDENCY"])["status"] == "IN_PROGRESS"
    assert aggregate(["BLOCKED"])["status"] == "FINISHED_WITHOUT_SUCCESS"
    assert aggregate(["SUCCEEDED", "BLOCKED"])["status"] == "PARTIAL_SUCCESS"
    assert canonical({"a": 1}) == '{"a":1}'
