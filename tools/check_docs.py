"""检查工作树的 Markdown 链接、标题锚点与方案索引。"""

from collections import Counter
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import subprocess
import sys
import unicodedata
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt

MARKDOWN = MarkdownIt("commonmark").enable("table")
ACTIVE_INDEX = Path("docs/方案/README.md")
ARCHIVE_INDEX = Path("archive/README.md")
EVIDENCE_PATH = re.compile(r"(?:^|[/\\])fileUploadPlatform_(?:tmp|datas)[/\\]", re.I)


@dataclass
class Link:
    line: int
    target: str
    index_entry: bool


@dataclass
class Document:
    anchors: set[str] = field(default_factory=set)
    links: list[Link] = field(default_factory=list)
    evidence: list[tuple[int, str]] = field(default_factory=list)


def parse_document(path: Path, root: Path, *, text: str | None = None) -> Document:
    doc = Document()
    relative_path = path.relative_to(root)
    tokens = MARKDOWN.parse(path.read_text(encoding="utf-8-sig") if text is None else text)
    section = ""
    column = 0
    line = 1
    for pos, token in enumerate(tokens):
        if token.map:
            line = token.map[0] + 1
        if token.type == "tr_open" or token.type == "table_close":
            column = 0
        elif token.type == "td_open":
            column += 1
        if token.type != "inline":
            continue
        children = token.children or []
        previous = tokens[pos - 1]
        if previous.type == "heading_open":
            title = "".join(
                item.content for item in children if item.type in {"text", "code_inline"}
            )
            base = "".join(
                ch
                for ch in title.strip().lower()
                if unicodedata.category(ch)[0] in "LMN" or ch in "-_ "
            ).replace(" ", "-")
            anchor = base
            suffix = 0
            while anchor in doc.anchors:
                suffix += 1
                anchor = f"{base}-{suffix}"
            doc.anchors.add(anchor)
            if previous.tag in {"h1", "h2"}:
                section = title
        entry = (relative_path == ACTIVE_INDEX and section == "当前活动方案") or (
            relative_path == ARCHIVE_INDEX and section == "已归档文档" and column == 2
        )
        for item in children:
            if item.type in {"softbreak", "hardbreak"}:
                line += 1
            elif item.type in {"link_open", "image"}:
                attr = "src" if item.type == "image" else "href"
                doc.links.append(Link(line, str(item.attrGet(attr)), entry))
            elif item.type == "code_inline" and EVIDENCE_PATH.search(item.content):
                doc.evidence.append((line, item.content))
    return doc


def git_paths(root: Path, *args: str) -> set[Path]:
    output = subprocess.check_output(["git", "--no-optional-locks", *args, "-z"], cwd=root)
    return {root / os.fsdecode(name) for name in output.split(b"\0") if name}


def check(root: Path) -> int:
    root = root.resolve()
    files = git_paths(root, "ls-files", "--cached", "--others", "--exclude-standard")
    changed = (
        git_paths(root, "diff", "--no-renames", "--name-only")
        | git_paths(root, "diff", "--cached", "--no-renames", "--name-only")
        | git_paths(root, "ls-files", "--others", "--exclude-standard")
    )
    docs = {
        path: parse_document(path, root)
        for path in sorted(files)
        if path.suffix.lower() == ".md" and path.resolve().is_relative_to(root) and path.is_file()
    }
    indexes = {
        root / ACTIVE_INDEX: root / "docs/方案",
        root / ARCHIVE_INDEX: root / "archive/方案",
    }
    entries = {index: Counter() for index in indexes}
    errors = []
    unchecked = []
    checked_links = 0

    for source, doc in docs.items():
        name = source.relative_to(root).as_posix()
        if source in changed:
            unchecked.extend(f"{name}:{line}  {value}" for line, value in doc.evidence)
        for link in doc.links:
            where = f"{name}:{link.line}  {unquote(link.target)}"
            url = urlsplit(link.target)
            if url.scheme or url.netloc:
                if source in changed:
                    unchecked.append(where)
                continue
            raw = unquote(url.path)
            if raw.startswith("/"):
                target = (root / raw.lstrip("/")).resolve()
            else:
                target = (source.parent / raw).resolve() if raw else source
            if not target.is_relative_to(root):
                if source in changed:
                    unchecked.append(where)
                continue
            plan_entry = (
                link.index_entry
                and source in indexes
                and target.parent in indexes.values()
                and target.suffix.lower() == ".md"
                and target.name != "README.md"
            )
            if plan_entry:
                if target.parent == indexes[source]:
                    entries[source][target] += 1
                else:
                    errors.append(f"{where}  正文位于另一类方案目录")
            if (
                not plan_entry
                and source not in changed
                and target not in changed
                and target / "README.md" not in changed
            ):
                continue
            checked_links += 1
            if not target.exists():
                errors.append(f"{where}  目标不存在")
            elif url.fragment:
                heading_file = target / "README.md" if target.is_dir() else target
                if heading_file in docs:
                    if unquote(url.fragment) not in docs[heading_file].anchors:
                        errors.append(f"{where}  标题锚点不存在")
                else:
                    unchecked.append(f"{where}  仅核对目标存在")

    for index, directory in indexes.items():
        name = index.relative_to(root).as_posix()
        if index not in docs:
            errors.append(f"{name}  方案索引缺失")
            continue
        plans = {p for p in docs if p.parent == directory and p.name != "README.md"}
        for plan in sorted(plans):
            count = entries[index][plan]
            if count != 1:
                errors.append(f"{name}  {plan.name}  正文应列一次，实际 {count} 次")

    if unchecked:
        print("未核验的外部链接、仓外证据及其他锚点")
        for item in sorted(set(unchecked)):
            print(f"  {item}")
    for issue in errors:
        print(f"错误  {issue}")
    print(f"检查 {checked_links} 处仓内链接及两份方案索引，发现 {len(errors)} 处错误。")
    return int(bool(errors))


def main() -> int:
    try:
        root = Path(
            os.fsdecode(
                subprocess.check_output(
                    ["git", "--no-optional-locks", "rev-parse", "--show-toplevel"]
                )
            ).strip()
        )
        return check(root)
    except (OSError, UnicodeError, ValueError, subprocess.CalledProcessError) as error:
        print(f"文档检查无法完成  {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
