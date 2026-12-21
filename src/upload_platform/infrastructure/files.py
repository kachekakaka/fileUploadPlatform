from contextlib import contextmanager
import json
import ntpath
import os
from pathlib import Path
import stat
from uuid import UUID

import yaml

from upload_platform.domain.core import Problem, uid

DEFAULT_MAX_MANIFEST_BYTES = 5 * 1024 * 1024
MAX_MANIFEST_BYTES_CEILING = 16 * 1024 * 1024


def validate_max_manifest_bytes(value) -> int:
    if type(value) is not int or not (0 < value <= MAX_MANIFEST_BYTES_CEILING):
        raise Problem(
            "configuration",
            f"清单大小上限必须为不超过 {MAX_MANIFEST_BYTES_CEILING} 字节的正整数",
        )
    return value


def manifest_limit_from_env() -> int:
    raw = os.getenv("UPLOAD_PLATFORM_MAX_MANIFEST_BYTES")
    if raw is None:
        return DEFAULT_MAX_MANIFEST_BYTES
    stripped = raw.strip()
    if not stripped or not stripped.isdigit():
        raise Problem(
            "configuration",
            f"UPLOAD_PLATFORM_MAX_MANIFEST_BYTES 必须为不超过 {MAX_MANIFEST_BYTES_CEILING} 字节的正整数",
        )
    return validate_max_manifest_bytes(int(stripped))


class UniqueSafeLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in result:
                raise Problem("invalid_manifest", "YAML 键必须是唯一字符串")
            result[key] = self.construct_object(value_node, deep=deep)
        return result


def parse_yaml(text):
    try:
        value = yaml.load(text, Loader=UniqueSafeLoader)
        if not isinstance(value, dict):
            raise ValueError("manifest 必须为对象")
        return value
    except (yaml.YAMLError, ValueError, RecursionError) as exc:
        raise Problem("invalid_manifest", "描述文件格式不正确或含不支持的 YAML tag") from exc


def lexical_root(value):
    # Pure normalization is used for idempotency BEFORE any filesystem access.
    if not isinstance(value, str) or not value or "\x00" in value:
        raise Problem("invalid_path", "目录路径无效")
    if value.startswith(("\\\\", "//")):
        raise Problem("invalid_path", "不允许 UNC 或设备路径")
    drive, rest = ntpath.splitdrive(value)
    if ":" in rest or (drive and not rest.startswith(("/", "\\"))):
        raise Problem("invalid_path", "不允许 ADS 或盘符相对路径")
    if not Path(value).is_absolute():
        raise Problem("invalid_path", "作品目录必须为本机绝对路径")
    return os.path.normcase(os.path.normpath(value))


def root_path(value, *, fixed_root=False):
    path = Path(lexical_root(str(value)))
    try:
        path = path.resolve(strict=True)
        if not path.is_dir():
            raise OSError()
        lexical_root(str(path))
        if fixed_root and path != Path(value):
            raise Problem("invalid_path", "已校验的目录位置已改变")
        return path
    except (OSError, RuntimeError) as exc:
        raise Problem("invalid_path", "作品目录不存在或不可访问") from exc


def relative_path(value):
    path = value.replace("\\", "/")
    if not path or path.startswith("/") or ":" in path or "\x00" in path:
        raise Problem("invalid_path", "素材必须是安全相对路径")
    if any(p in ("..", "") for p in path.split("/")):
        raise Problem("invalid_path", "不允许路径穿越")
    if any(p.rstrip(" .") != p or p == "." for p in path.split("/")):
        raise Problem("invalid_path", "不允许含歧义的路径段")
    return path


def reject_reparse_root(raw_directory: str) -> None:
    """在 resolve() 之前检查源目录自身及可达父链是否为符号链接、目录联接或重解析点。"""
    normalized = Path(lexical_root(str(raw_directory)))
    current = normalized
    while True:
        if is_reparse_point(current):
            raise Problem(
                "unsupported_reparse_point",
                "源根目录或其路径段不能是符号链接、目录联接或重解析点",
                details={"directory": str(normalized), "segment": str(current)},
            )
        if current.parent == current:
            break
        current = current.parent


def directory_info(directory, relative, *, fixed_root=False):
    return directory_info_at(root_path(directory, fixed_root=fixed_root), relative)


def directory_info_at(root: Path, relative, *, verified_dirs: set[Path] | None = None):
    """在本次已解析的素材根下检查目录，逐项复核路径链和可读性。"""
    rel = relative_path(relative)
    reject_reparse_chain(root, rel, verified_dirs=verified_dirs)
    candidate = root / rel
    try:
        resolved = candidate.resolve(strict=True)
        if not resolved.is_relative_to(root) or not resolved.is_dir():
            raise OSError()
        if verified_dirs is not None and Path(lexical_root(str(resolved))) != Path(
            lexical_root(str(candidate))
        ):
            # 路径解析与预期不一致时（例如并发替换为根内联接），立即绕过缓存完整复查路径链。
            reject_reparse_chain(root, rel)
        # 核验目录可读性（不读取任何文件内容）
        with os.scandir(candidate):
            pass
    except Problem:
        raise
    except (OSError, RuntimeError) as exc:
        raise Problem(
            "invalid_path",
            "目录不存在、不可读、不是文件夹或已越出作品目录",
            details={"relative_path": rel},
        ) from exc
    if verified_dirs is not None:
        verified_dirs.add(candidate)
    return {"relative_path": rel}


def _entry_info(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise Problem(
            "invalid_path", "无法检查路径属性或缺少访问权限", details={"path": str(path)}
        ) from exc


def is_reparse_stat(info: os.stat_result | None) -> bool:
    """根据已取得的 stat/lstat 结果判断是否为符号链接或重解析点（不再触发额外系统调用）。"""
    if info is None:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    attrs = getattr(info, "st_file_attributes", 0)
    return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


_is_reparse = is_reparse_stat


def is_reparse_point(path: Path) -> bool:
    """检查路径本身是否为符号链接、目录联接或其他重解析点（不跟随目标）。"""
    return _is_reparse(_entry_info(path))


def reject_reparse_chain(
    root: Path, rel: str, *, verified_dirs: set[Path] | None = None
) -> os.stat_result | None:
    """逐段拒绝链接和重解析点，返回末段已读取的属性。"""
    current = root
    if verified_dirs is None or current not in verified_dirs:
        info = _entry_info(current)
        if _is_reparse(info):
            raise Problem(
                "unsupported_reparse_point",
                "源根目录不能是符号链接或目录联接",
                details={"relative_path": rel},
            )
        if verified_dirs is not None and info is not None and stat.S_ISDIR(info.st_mode):
            verified_dirs.add(current)
    segments = rel.split("/")
    for segment in segments[:-1]:
        current = current / segment
        if verified_dirs is not None and current in verified_dirs:
            continue
        info = _entry_info(current)
        if _is_reparse(info):
            raise Problem(
                "unsupported_reparse_point",
                "文件集默认不跟随符号链接、目录联接或重解析点",
                details={"relative_path": rel, "segment": segment},
            )
        if verified_dirs is not None and info is not None and stat.S_ISDIR(info.st_mode):
            verified_dirs.add(current)
    leaf = segments[-1]
    current = current / leaf
    info = _entry_info(current)
    if _is_reparse(info):
        raise Problem(
            "unsupported_reparse_point",
            "文件集默认不跟随符号链接、目录联接或重解析点",
            details={"relative_path": rel, "segment": leaf},
        )
    return info


@contextmanager
def _open_asset_at(
    root: Path,
    relative,
    *,
    text=False,
    reject_reparse=False,
    verified_dirs: set[Path] | None = None,
):
    rel = relative_path(relative)
    entry = reject_reparse_chain(root, rel, verified_dirs=verified_dirs) if reject_reparse else None
    candidate = root / rel
    handle = None
    try:
        if os.name == "nt" and reject_reparse:
            # 逐段 lstat 已排除联接。实际位置由下方同一可读句柄核对，避免 resolve 再打开一次。
            if entry is None or not stat.S_ISREG(entry.st_mode):
                raise OSError()
        else:
            resolved = candidate.resolve(strict=True)
            if not resolved.is_relative_to(root) or not resolved.is_file():
                raise OSError()
        handle = open(candidate, "r" if text else "rb", **({"encoding": "utf-8"} if text else {}))
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise OSError()
        if os.name == "nt":
            import msvcrt
            import win32file

            try:
                final = win32file.GetFinalPathNameByHandle(msvcrt.get_osfhandle(handle.fileno()), 0)
            except win32file.error as exc:
                raise OSError() from exc
            if final.startswith("\\\\?\\UNC\\"):
                raise OSError()
            final = Path(lexical_root(final.removeprefix("\\\\?\\")))
        else:
            final = candidate.resolve(strict=True)
        if not final.is_relative_to(root):
            raise OSError()
        if (
            reject_reparse
            and verified_dirs is not None
            and final != Path(lexical_root(str(candidate)))
        ):
            # 实际打开句柄的最终路径与预期不一致（例如中间目录被替换为根内联接），绕过缓存复查整条链。
            reject_reparse_chain(root, rel)
    except Problem:
        if handle:
            handle.close()
        raise
    except (OSError, RuntimeError) as exc:
        if handle:
            handle.close()
        raise Problem(
            "invalid_path",
            "文件不存在、不可读、非普通文件或已越出作品目录",
            details={"relative_path": rel},
        ) from exc
    try:
        yield handle, rel, info
    finally:
        handle.close()


@contextmanager
def open_asset(directory, relative, *, text=False, fixed_root=False, reject_reparse=False):
    root = root_path(directory, fixed_root=fixed_root)
    with _open_asset_at(root, relative, text=text, reject_reparse=reject_reparse) as (handle, _, _):
        yield handle


def asset_info_at(
    root: Path, relative, *, reject_reparse=True, verified_dirs: set[Path] | None = None
):
    """只复用本次已解析的根路径，元信息取自实际打开且已核准的文件。"""
    with _open_asset_at(
        root, relative, reject_reparse=reject_reparse, verified_dirs=verified_dirs
    ) as (_, rel, info):
        return {"relative_path": rel, "size": info.st_size, "mtime_ns": info.st_mtime_ns}


def asset_info(directory, relative, *, fixed_root=False, reject_reparse=False):
    root = root_path(directory, fixed_root=fixed_root)
    return asset_info_at(root, relative, reject_reparse=reject_reparse)


def read_bounded_bytes(directory, relative, *, fixed_root=False, max_bytes=None) -> bytes:
    limit = (
        validate_max_manifest_bytes(max_bytes)
        if max_bytes is not None
        else manifest_limit_from_env()
    )
    with open_asset(directory, relative, fixed_root=fixed_root) as handle:
        content = handle.read(limit + 1)
    if len(content) > limit:
        raise Problem("invalid_manifest", f"配置超过上限（{limit} 字节）")
    return content


def decode_manifest_text(content: bytes) -> str:
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise Problem("invalid_manifest", "配置必须使用 UTF-8 编码") from exc


def read_manifest(directory, *, max_bytes=None):
    return parse_yaml(
        decode_manifest_text(read_bounded_bytes(directory, "upload.yaml", max_bytes=max_bytes))
    )


def atomic_write(path, text):
    """Only remove the uniquely created temporary file owned by this operation."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uid() + ".tmp")
    try:
        with open(temporary, "x", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name == "nt":
            import win32file

            win32file.MoveFileEx(str(temporary), str(path), 0x1 | 0x8)
        else:
            os.replace(temporary, path)
            fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        if temporary.exists():
            temporary.unlink()


def write_json(path, data):
    atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False))


def prepare(directory, *, ready=False, max_bytes=None):
    directory = root_path(directory)
    path = directory / "upload.yaml"
    lock = directory / ".upload-platform-manifest.lock"
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        raise Problem(
            "manifest_locked", "描述文件有独占锁；确认原操作结束后再处理该锁", 409
        ) from exc
    try:
        if path.exists():
            value = read_manifest(str(directory), max_bytes=max_bytes)
        else:
            value = {
                "version": 1,
                "work": {"ready": False, "title": "待编辑作品"},
                "assets": {"videos": []},
                "upload_units": [],
            }
        work = value.setdefault("work", {})
        if not isinstance(work, dict):
            raise Problem("invalid_manifest", "work 必须为对象")
        needs_write = "id" not in work
        if not needs_write:
            try:
                UUID(work["id"])
            except (ValueError, TypeError, AttributeError) as exc:
                raise Problem("invalid_manifest", "已有 work.id 非法，不自动替换") from exc
        else:
            work["id"] = uid()
        if ready:
            from upload_platform.application.manifest import validate_manifest

            needs_write = needs_write or work.get("ready") is not True
            work["ready"] = True
            validate_manifest(str(directory), value)
        if needs_write:
            atomic_write(path, yaml.safe_dump(value, allow_unicode=True, sort_keys=False))
        return value
    finally:
        os.close(fd)
        lock.unlink()
